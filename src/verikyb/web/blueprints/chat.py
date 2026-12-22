"""The chat beside every tab of both workspaces. A question goes to the API; its answer streams
back as server-sent events of HTML that HTMX puts in the page.

`thinking` says what the assistant is doing, until the reply begins, and how full the model's context
is. `token` adds a piece of the reply, escaped: the model's text is shown as text, whatever it
contains. `answer` then replaces the whole bubble with the answer as stored, which can differ: a
reply that cites nothing, or a source the request does not hold, is stored as a refusal. A question
whose answer never arrived (the page moved on mid-answer, or answering failed) opens its stream
again when the panel is shown; the API answers each question once and replays it after that.
"""

import logging
from collections.abc import Iterator
from dataclasses import dataclass

from flask import Blueprint, Response, abort, render_template, request, stream_with_context
from flask.typing import ResponseReturnValue
from markupsafe import escape

from verikyb.models import WORKSPACE_TABS, ChatMessage, Tab, Thinking, Workspace
from verikyb.web.api_client import ApiClient, ApiError, ApiRejectedError, ApiUnavailableError
from verikyb.web.sse import sse
from verikyb.web.users import require_sign_in, user_api

logger = logging.getLogger(__name__)
bp = Blueprint("chat", __name__, url_prefix="/chat")
bp.before_request(require_sign_in)

WORKSPACES = ", ".join(f'"{workspace}"' for workspace in Workspace)  # quoted: "due-diligence" has a hyphen
TABS = ", ".join(sorted({tab for tabs in WORKSPACE_TABS.values() for tab in tabs}))
THREAD = f"/<any({WORKSPACES}):workspace>/<request_id:request_id>/<any({TABS}):tab>"
LOST = "No answer: it could not be finished. Try again."


@dataclass(frozen=True)
class ChatPanel:
    """What the panel shows: the reader's own conversation about the request, the same on every tab;
    the open tab's suggestions; and which questions are answered."""

    workspace: Workspace
    request_id: str
    tab: Tab
    messages: list[ChatMessage]
    suggestions: list[str]

    @property
    def answered(self) -> set[str]:
        return {m.reply_to for m in self.messages if m.reply_to}


def chat_panel(api: ApiClient, request_id: str, workspace: Workspace, tab: Tab) -> ChatPanel | None:
    """The panel for a workspace's tab, or None when the chat cannot be reached: the tab itself
    still shows, and the panel says the chat is unavailable."""
    try:
        thread = api.chat_thread(request_id, workspace, tab)
    except ApiError as error:
        logger.warning("the chat of %s %s %s is unavailable: %s", request_id, workspace, tab, error)
        return None
    return ChatPanel(workspace=workspace, request_id=request_id, tab=tab, messages=thread.messages, suggestions=thread.suggestions)


@bp.post(THREAD)
def ask(workspace: str, request_id: str, tab: str) -> ResponseReturnValue:
    """Answers HTMX with the question and the bubble its reply streams into; the `X-Asked` header
    tells the form it may clear. Refused (blank, too long), it answers with an error bubble and
    no header, so what was typed stays in the box."""
    chosen, page = _thread(workspace, tab)
    try:
        question = user_api().ask(request_id, chosen, page, request.form.get("question", ""))
    except ApiRejectedError as error:
        return render_template("chat/_message.html", message=None, error=f"Not asked: {error.reason}")
    return render_template("chat/_exchange.html", question=question), {"X-Asked": "yes"}


@bp.get(THREAD + "/<message_id>/answer")
def answer(workspace: str, request_id: str, tab: str, message_id: str) -> Response:
    chosen, page = _thread(workspace, tab)
    api = user_api()  # before the generator: the client needs the signed-in user

    def stream() -> Iterator[str]:
        try:
            for part in api.answer(request_id, chosen, page, message_id):
                if isinstance(part, str):
                    yield sse("token", str(escape(part)))
                elif isinstance(part, Thinking):
                    yield sse("thinking", render_template("chat/_thinking.html", stage=part).strip())
                else:
                    yield sse("answer", _bubble(part, None))
        except ApiRejectedError as error:
            yield sse("answer", _bubble(None, f"No answer: {error.reason}"))
        except ApiUnavailableError as error:
            logger.warning("the answer to %s broke off: %s", message_id, error)
            yield sse("answer", render_template("chat/_lost.html", workspace=chosen, request_id=request_id, tab=page, message_id=message_id, error=LOST).strip())

    return Response(stream_with_context(stream()), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@bp.get(THREAD + "/<message_id>")
def pending(workspace: str, request_id: str, tab: str, message_id: str) -> str:
    """The bubble that streams a question's answer: what "Try again" puts back in the page."""
    chosen, page = _thread(workspace, tab)
    return render_template("chat/_pending.html", workspace=chosen, request_id=request_id, tab=page, message_id=message_id)


def _thread(workspace: str, tab: str) -> tuple[Workspace, Tab]:
    """The workspace and tab, when the workspace has that tab; anything else is a 404 before the API."""
    chosen, page = Workspace(workspace), Tab(tab)
    if page not in WORKSPACE_TABS[chosen]:
        abort(404)
    return chosen, page


def _bubble(message: ChatMessage | None, error: str | None) -> str:
    return render_template("chat/_message.html", message=message, error=error).strip()  # no blank lines: they would be empty data lines
