"""The chat assistant: answers an analyst's question about one request's customer, from the
evidence the open tab cites, citing it, and refusing otherwise.

0. A question that reads as an instruction to the assistant is not answered, and one that asks
   for a decision is turned away (a reviewer decides). Neither reaches a model.
1. The open tab's content is the context (`context.tab_content`); the evidence it cites is the
   scope (`context.cited_evidence`).
2. The evidence search ranks the scope against the question; if the search models are out, the
   scope is used as it is.
3. The chat model answers from the content and the best evidence, citing evidence IDs in square
   brackets, streamed as it is written.
4. Checked in code: the answer must cite evidence, and only evidence in the scope. One that cites
   none, or any ID outside the scope (a source it was never given), is replaced by "I don't have
   evidence for that."
5. Without a model, the questions people ask most are answered in code, from the case file
   (without_model.py); for any other, the answer lists the closest evidence and says so. No evidence
   in scope, and nothing to work out, is the refusal at once.

Each stage is yielded as it begins (`Thinking`), with how full the model's context is, so whoever
asked sees what is going on.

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
from typing import Any

from litellm.types.llms.openai import AllMessageValues

from verikyb.agents.tools import as_json
from verikyb.case import CaseState
from verikyb.chat import without_model
from verikyb.chat.context import cited_evidence
from verikyb.chat.history import AlreadyAnsweredError, ChatHistory
from verikyb.chat.without_model import File
from verikyb.guardrails.injection import InjectionDetector, as_data, normalised
from verikyb.guardrails.output_checks import cited_ids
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
EVIDENCE_LIMIT = 6  # evidence records sent with a question
HISTORY_LIMIT = 6  # earlier messages of the thread sent with a question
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
        self._llm = llm  # None: no model that streams, so answers list the closest evidence
        self._answering: dict[str, asyncio.Lock] = {}  # question ID -> held while it is answered
        self._search = search
        self._injection = injection
        self._injection_score = injection_score
        self.history = history

    async def answer(self, case: CaseState, question: ChatMessage, content: dict[str, Any], file: File) -> AsyncIterator[str | Thinking | ChatMessage]:
        """Yields each stage as it begins, the reply in pieces as it is written, then the answer as
        stored. `file` is what an answer without a model is worked out from."""
        if question.role is not ChatRole.USER or question.request_id != case.request.request_id:
            raise ValueError(f"{question.message_id} is not a question about {case.request.request_id}")
        lock = self._answering.setdefault(question.message_id, asyncio.Lock())
        try:
            async with lock:
                async for item in self._answer(case, question, content, file):
                    yield item
        finally:
            if not lock.locked():
                self._answering.pop(question.message_id, None)

    async def _answer(self, case: CaseState, question: ChatMessage, content: dict[str, Any], file: File) -> AsyncIterator[str | Thinking | ChatMessage]:
        if stored := await asyncio.to_thread(self.history.answer_to, question.message_id):
            yield stored
            return
        yield Thinking(text="Reading your question")
        text, cited, use, computed = await self._turned_away(question.content), list[str](), None, False
        if text is None:
            scope = cited_evidence(case, content)
            found = []
            if scope:
                yield Thinking(text=f"Searching {len(scope)} evidence record{'' if len(scope) == 1 else 's'}")
                found = await self._found(question.content, scope)
            text = ""
            if found:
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
                    text, use = "", None
                finally:
                    with suppress(ValueError):  # a reader in another context: the variable dies with it
                        SPEND.reset(spend)
            if use is None:  # no model wrote it: worked out from the case file, whose own evidence it cites
                worked_out = await asyncio.to_thread(without_model.answer, question.content, file)
                computed, text = worked_out is not None, worked_out or (_closest(found) if found else "")
            cited = cited_ids(text)
            known = {e.evidence_id for e in (case.evidence if computed else scope)}
            outside = [i for i in cited if i not in known]
            if outside:
                logger.warning("answer to %s cited evidence outside its scope: %s", question.message_id, outside)
            if outside or not (cited or computed):
                text, cited, computed = REFUSAL, [], False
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

    async def _found(self, question: str, scope: list[Evidence]) -> list[Evidence]:
        try:
            return await self._search.search(question, scope, EVIDENCE_LIMIT)
        except EvidenceSearchUnavailableError as error:
            logger.warning("evidence search unavailable, answering from the scope as it is: %s", error)
            return scope[:EVIDENCE_LIMIT]

    async def _messages(self, question: ChatMessage, content: dict[str, Any], found: list[Evidence]) -> list[AllMessageValues]:
        """The prompt; the thread's earlier turns, before this question; then the tab's content,
        the evidence and the question, each fenced as data."""
        thread = await asyncio.to_thread(self.history.thread, question.request_id, question.workspace, question.tab)
        before = next((n for n, m in enumerate(thread) if m.message_id == question.message_id), len(thread))
        earlier = [_turn(m) for m in thread[:before]][-HISTORY_LIMIT:]
        records = [e.model_dump(mode="json", include={"evidence_id", "source", "excerpt"}) for e in found]
        facts = "\n".join((as_data(f"{question.tab} tab", as_json(content)), as_data("evidence", as_json(records)), as_data("question", question.content)))
        return [{"role": "system", "content": load_prompt("chat").render()}, *earlier, {"role": "user", "content": facts}]


def _turn(message: ChatMessage) -> AllMessageValues:
    if message.role is ChatRole.USER:
        return {"role": "user", "content": message.content}
    return {"role": "assistant", "content": message.content}


def _closest(found: list[Evidence]) -> str:
    return "\n".join([NO_MODEL, *(f"- {e.excerpt} [{e.evidence_id}]" for e in found[:3])])
