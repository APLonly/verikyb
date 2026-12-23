"""The chat beside every tab: one conversation per person and request, the same on every tab, and
nobody else's to read. A question is saved by a POST; its answer streams from a GET as server-sent
events, and is stored once.

Saving the question first means reading the answer changes nothing a second read would see: a
browser that reconnects gets the stored answer again, and no second model call.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import StreamingResponse

from verikyb.api.dependencies import Anyone, AssistantDep, PipelineDep
from verikyb.api.schemas import ChatQuestion, ChatThread, ErrorResponse
from verikyb.chat.context import File
from verikyb.chat.suggested_questions import suggested_questions
from verikyb.finance.concentration import concentration
from verikyb.models import WORKSPACE_TABS, ChatMessage, ChatRole, Tab, Thinking, Workspace

logger = logging.getLogger(__name__)
THREAD = "/requests/{request_id}/chat/{workspace}/{tab}"
FAILED = "The answer could not be finished. Ask again."

router = APIRouter(
    tags=["chat"],
    responses={
        401: {"model": ErrorResponse, "description": "No valid API token (when one is set), or no user or persona given"},
        403: {"model": ErrorResponse, "description": "The persona may not do this"},
        404: {"model": ErrorResponse, "description": "No request has this ID, the workspace has no such tab, or the caller asked no such question on it"},
    },
)


@router.get(THREAD, summary="The caller's own conversation about a request, and a tab's suggested questions")
async def thread(actor: Anyone, request_id: str, workspace: Workspace, tab: Tab, pipeline: PipelineDep, assistant: AssistantDep) -> ChatThread:
    """The messages are the same on every tab: what the caller asked anywhere in the request, and
    the answers. The suggestions are the tab's."""
    _check(workspace, tab)
    _, messages = await asyncio.gather(pipeline.load(request_id), asyncio.to_thread(assistant.history.thread, request_id, actor.user_id))  # 404 for an unknown request
    return ChatThread(messages=messages, suggestions=suggested_questions(workspace, tab, actor.persona))


@router.post(THREAD, status_code=status.HTTP_201_CREATED, summary="Ask a question on a tab")
async def ask(actor: Anyone, request_id: str, workspace: Workspace, tab: Tab, body: ChatQuestion, pipeline: PipelineDep, assistant: AssistantDep) -> ChatMessage:
    """Saves the question (1 to 1,000 characters, trimmed) and returns it; its answer streams from
    `GET .../{message_id}/answer`."""
    _check(workspace, tab)
    await pipeline.load(request_id)
    question = ChatMessage(message_id=uuid.uuid4().hex, request_id=request_id, workspace=workspace, tab=tab, role=ChatRole.USER, content=body.question, user_id=actor.user_id, created_at=datetime.now(UTC))
    await asyncio.to_thread(assistant.history.add, question)
    return question


@router.get(
    THREAD + "/{message_id}/answer",
    summary="Stream a question's answer",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}, "description": "Server-sent events: `thinking` (a Thinking) as each stage begins, `token` (a JSON string) for each piece, then `answer` (the stored ChatMessage), or `error`"}},
)
async def answer(actor: Anyone, request_id: str, workspace: Workspace, tab: Tab, message_id: str, pipeline: PipelineDep, assistant: AssistantDep) -> StreamingResponse:
    """`event: thinking` as each stage begins, with how full the model's context is once that is known;
    `event: token` for each piece of the reply as it is written; then `event: answer`, the
    answer as stored, which can differ: a reply that cites nothing, or a source the request does
    not hold, is stored as a refusal. A question already answered gets just its `answer`. If
    answering fails, `event: error` says so and nothing is stored, so the question can be asked again.

    Everything that can be refused (a question that is unknown or somebody else's, a request that
    is gone) is checked before the stream opens, so it gets a status code, not an event."""
    _check(workspace, tab)
    question, stored = await asyncio.gather(asyncio.to_thread(assistant.history.get, message_id), asyncio.to_thread(assistant.history.answer_to, message_id))
    if question is None or question.role is not ChatRole.USER or (question.user_id, question.request_id, question.workspace, question.tab) != (actor.user_id, request_id, workspace, tab):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no question {message_id} of yours on this tab")
    if stored:
        return _streamed(_replayed(stored))
    view, portfolio = await asyncio.gather(pipeline.load(request_id), pipeline.portfolio())
    file = File(view.case, pipeline.deps.questionnaire, concentration(view.case, portfolio, pipeline.deps.high_risk))

    async def stream() -> AsyncIterator[str]:
        try:
            async for part in assistant.answer(question, file):
                yield _event("token", json.dumps(part)) if isinstance(part, str) else _event("thinking" if isinstance(part, Thinking) else "answer", part.model_dump_json())
        except Exception:  # the stream has begun: an error page is no longer possible, so say it in the stream
            logger.exception("answering %s failed", message_id)
            yield _event("error", json.dumps(FAILED))

    return _streamed(stream())


async def _replayed(stored: ChatMessage) -> AsyncIterator[str]:
    yield _event("answer", stored.model_dump_json())


def _streamed(events: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(events, media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _check(workspace: Workspace, tab: Tab) -> None:
    if tab not in WORKSPACE_TABS[workspace]:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"the {workspace} workspace has no {tab} tab")


def _event(name: str, data: str) -> str:
    """One event. Every data payload is one line of JSON, so it cannot end the event early."""
    return f"event: {name}\ndata: {data}\n\n"
