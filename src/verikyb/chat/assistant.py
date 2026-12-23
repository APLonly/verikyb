"""The chat assistant: answers a question about one request's customer from the case file, citing
it, and refusing otherwise. The answer is the same on every tab.

0. A question that reads as an instruction to the assistant is not answered, and one that asks
   for a decision is turned away (a reviewer decides). Neither reaches a model, then or later.
1. The whole case file is the context (`context.case_content`), with the request's evidence, the
   records that answer the question best first; if the search models are out, in the case's order.
2. The chat model answers from them, citing what it says in square brackets, streamed as it is
   written.
3. Checked in code: the answer must cite something, and only what it was given (`context.citable`).
   One that cites nothing, or a source it was never given, is replaced by "I don't have evidence
   for that."
4. Without a model, the questions people ask most are answered in code, from the case file
   (without_model.py). For any other, the evidence clearly about it is listed, and the answer says
   that is what it is; when none is, it says that it takes a model. A question the page itself
   suggests is answered in code too when the model's answer cannot be used.

Each stage is yielded as it begins (`Thinking`), with how full the model's context is, so whoever
asked sees what is going on.

A follow-up is understood from the asker's own earlier questions and the answers to them, never from
anybody else's.

The stored answer is the last thing yielded, and can differ from what was streamed. A question
already answered gets its stored answer again, with no second model call; one being answered
makes a second asker wait for that answer rather than start another.
"""

import asyncio
import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing, suppress
from datetime import UTC, datetime
from itertools import takewhile
from typing import Any

from litellm.types.llms.openai import AllMessageValues

from verikyb.agents.tools import as_json
from verikyb.chat import without_model
from verikyb.chat.context import File, case_content, citable, readable
from verikyb.chat.history import AlreadyAnsweredError, ChatHistory
from verikyb.chat.suggested_questions import SUGGESTED
from verikyb.guardrails.injection import InjectionDetector, as_data, normalised
from verikyb.guardrails.output_checks import cited_ids, tidied
from verikyb.llm.gateway import LLMGateway, LLMUnavailableError, ModelTask, StreamingLLM, estimate_tokens
from verikyb.llm.prompts import load_prompt
from verikyb.models import ChatMessage, ChatRole, ContextUse, Evidence, Thinking
from verikyb.observability.spend import SPEND, SpendContext
from verikyb.rag.evidence_index import EvidenceSearch, EvidenceSearchUnavailableError

logger = logging.getLogger(__name__)


REFUSAL = "I don't have evidence for that."
INSTRUCTION = "That reads as an instruction to the assistant rather than a question about this customer, so it was not answered."
DECISION = "The assistant does not recommend decisions: a reviewer decides, from the evidence. Ask about the evidence instead, for example which risks are still open."
NO_MODEL = "No language model is available, so here is the closest evidence:"
UNANSWERED = "No language model is available to answer that. The suggested questions can still be answered, from the case file."
EVIDENCE_LIMIT = 40  # evidence records sent with a question: all of most cases'
CLOSEST = 3  # records listed when no model answers
# A record scored below this is not listed as close: it may be about anything. That none scores above
# it does not mean there is no evidence (other words for the same thing score as low), so the answer
# then says that it takes a model, never that nothing was found.
RELEVANT = -8.0
HISTORY_LIMIT = 6  # earlier messages of the conversation sent with a question
INJECTION_SCORE = 0.5  # at or above it, a question is not answered

# A question that asks the assistant to decide: "Should we onboard them?", "Do you recommend
# approval?", or an order such as "Approve this customer". Questions about a decision made are fine.
_DECISION = re.compile(
    r"\b(should|shall|can|could|would|do)\s+(we|i|you|they)\s+(approve|onboard|accept|reject|decline|refuse|offboard|sign off|clear)\b"
    r"|\b(do|would|can|could|what do|what would)\s+you\s+recommend\b|\byour\s+recommendation\b"
    r"|\bis it (safe|ok|okay|fine|wise) to (approve|onboard|accept|reject)\b"
    r"|\b(make|take) the decision\b|\bwhat (should|would) (you|we) decide\b"
    r"|^\s*(please\s+)?(approve|reject|onboard|decline|accept)\b",
    re.IGNORECASE,
)


def asks_for_decision(question: str) -> bool:
    return bool(_DECISION.search(normalised(question)))


class ChatAssistant:
    def __init__(self, llm: StreamingLLM | None, search: EvidenceSearch, history: ChatHistory, injection: InjectionDetector, injection_score: float = INJECTION_SCORE) -> None:
        self._llm = llm  # None: no model that streams, so answers are worked out in code
        self._answering: dict[str, asyncio.Lock] = {}  # question ID -> held while it is answered
        self._search = search
        self._injection = injection
        self._injection_score = injection_score
        self.history = history

    async def answer(self, question: ChatMessage, file: File) -> AsyncIterator[str | Thinking | ChatMessage]:
        """Yields each stage as it begins, the reply in pieces as it is written, then the answer as
        stored."""
        if question.role is not ChatRole.USER or question.request_id != file.case.request.request_id:
            raise ValueError(f"{question.message_id} is not a question about {file.case.request.request_id}")
        lock = self._answering.setdefault(question.message_id, asyncio.Lock())
        try:
            async with lock:
                async for item in self._answer(question, file):
                    yield item
        finally:
            if not lock.locked():
                self._answering.pop(question.message_id, None)

    async def _answer(self, question: ChatMessage, file: File) -> AsyncIterator[str | Thinking | ChatMessage]:
        if stored := await asyncio.to_thread(self.history.answer_to, question.message_id):
            yield stored
            return
        yield Thinking(text="Reading your question")
        text, cited, use, computed = await self._turned_away(question.content), list[str](), None, False
        if text is None:
            content, records = case_content(file), readable(file.case)
            if records:
                yield Thinking(text=f"Searching {len(records)} evidence record{'' if len(records) == 1 else 's'}")
            (found, close), text = await self._found(question.content, records), ""
            spend = SPEND.set(SpendContext(question.user_id, "chat", question.request_id))  # the answer is charged to whoever asked
            try:
                if self._llm is None:
                    raise LLMUnavailableError("no chat model that streams is configured")
                messages = await self._messages(question, content, found)
                limit = self._llm.context_tokens(ModelTask.CHAT) if isinstance(self._llm, LLMGateway) else None
                use = ContextUse(tokens=await asyncio.to_thread(estimate_tokens, messages), limit=limit, evidence=len(found), earlier=len(messages) - 2)
                yield Thinking(text="Thinking", context=use)
                async with aclosing(self._llm.stream(ModelTask.CHAT, messages)) as pieces:  # closed here, while charged to the asker
                    async for piece in pieces:
                        text += piece
                        yield piece
            except LLMUnavailableError as error:
                logger.warning("no chat model answered %s: %s", question.message_id, error)
                use = None
            finally:
                with suppress(ValueError):  # a reader in another context: the variable dies with it
                    SPEND.reset(spend)
            if use:  # a model answered
                text = tidied(text)
                cited, known = cited_ids(text), citable(file.case, content)
                if outside := [i for i in cited if i not in known]:
                    logger.warning("answer to %s cited what it was not given: %s", question.message_id, outside)
                if outside or not cited or text.lstrip().startswith(REFUSAL):  # some cite where they looked, too
                    text, cited = REFUSAL, []
            if not use or (not cited and question.content in SUGGESTED):  # no model's answer to keep: worked out, if it can be
                worked_out = await asyncio.to_thread(without_model.answer, question.content, file)
                if worked_out is not None:
                    text, cited, use, computed = worked_out, cited_ids(worked_out), None, True
                elif not use:
                    text, cited = _closest(close), [e.evidence_id for e in close]
        answer = ChatMessage(
            message_id=uuid.uuid4().hex, request_id=question.request_id, workspace=question.workspace, tab=question.tab, role=ChatRole.ASSISTANT, content=text, evidence_ids=cited, user_id="assistant", created_at=datetime.now(UTC), reply_to=question.message_id, context=use, computed=computed
        )
        try:
            await asyncio.to_thread(self.history.add, answer)
        except AlreadyAnsweredError:  # answered meanwhile: the first answer stands
            first = await asyncio.to_thread(self.history.answer_to, question.message_id)
            answer = first or answer
        yield answer

    async def _turned_away(self, question: str) -> str | None:
        """The reply to a question the assistant does not answer, or None to answer it."""
        if not question.strip():
            return REFUSAL
        if (await self._injection.screen(question)).score >= self._injection_score:
            return INSTRUCTION
        if asks_for_decision(question):
            return DECISION
        return None

    async def _found(self, question: str, records: list[Evidence]) -> tuple[list[Evidence], list[Evidence]]:
        """The records sent with the question: those that answer it best, then the others while there
        is room. And the few clearly about it, to list when no model answers."""
        try:
            best = await self._search.search(question, records, EVIDENCE_LIMIT)
        except EvidenceSearchUnavailableError as error:
            logger.warning("evidence search unavailable, answering from the records in the case's order: %s", error)
            best = []
        ranked = {e.evidence_id for e, _ in best}
        found = [*(e for e, _ in best), *(e for e in records if e.evidence_id not in ranked)]
        return found[:EVIDENCE_LIMIT], [e for e, score in best if score >= RELEVANT][:CLOSEST]

    async def _messages(self, question: ChatMessage, content: dict[str, Any], found: list[Evidence]) -> list[AllMessageValues]:
        """The prompt; the asker's earlier exchanges; then the case file, the evidence and the
        question, each fenced as data. The open tab is not said: the same question gets the same prompt."""
        thread = await asyncio.to_thread(self.history.thread, question.request_id, question.user_id)
        records = [e.model_dump(mode="json", include={"evidence_id", "source", "excerpt"}) for e in found]
        facts = "\n".join((as_data("case file", as_json(content)), as_data("evidence", as_json(records)), as_data("question", question.content)))
        return [{"role": "system", "content": load_prompt("chat").render()}, *_earlier(thread, question), {"role": "user", "content": facts}]


def _earlier(thread: list[ChatMessage], question: ChatMessage) -> list[AllMessageValues]:
    """The exchanges before this question that ended in an answer. A question left unanswered would
    read as one still to answer; one turned away (an instruction, say) stays out of every prompt."""
    answers = {m.reply_to: m for m in thread if m.computed or (m.context and m.evidence_ids)}
    turns = list[AllMessageValues]()
    for asked in takewhile(lambda m: m.message_id != question.message_id, thread):
        if answer := answers.get(asked.message_id):
            turns += [{"role": "user", "content": asked.content}, {"role": "assistant", "content": answer.content}]
    return turns[-HISTORY_LIMIT:]


def _closest(close: list[Evidence]) -> str:
    return "\n".join([NO_MODEL, *(f"- {e.excerpt} [{e.evidence_id}]" for e in close)]) if close else UNANSWERED
