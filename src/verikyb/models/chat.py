"""The chat's messages. Each keeps the tab it was asked beside; a conversation is one person's, about
one request, on all of them."""

from enum import StrEnum
from typing import Self

from pydantic import AwareDatetime, model_validator

from verikyb.models.common import WORKSPACE_TABS, DomainModel, RequestId, Tab, Workspace


class ChatRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


class ContextUse(DomainModel):
    """What an answer's prompt held, against what the model can take in. Tokens are counted before the
    call: an estimate, within a tenth or so."""

    tokens: int
    limit: int | None = None  # what the model can take in; None when config/models.yaml does not say
    evidence: int = 0  # evidence records in it
    earlier: int = 0  # earlier messages of the conversation in it


class Thinking(DomainModel):
    """What the assistant is doing, before it has anything to show for it."""

    text: str
    context: ContextUse | None = None


class ChatMessage(DomainModel):
    message_id: str
    request_id: RequestId
    workspace: Workspace
    tab: Tab
    role: ChatRole
    content: str
    evidence_ids: list[str] = []
    user_id: str
    created_at: AwareDatetime
    reply_to: str | None = None  # an answer's question
    context: ContextUse | None = None  # on an answer a model wrote
    computed: bool = False  # an answer worked out from the case file in code, as no model answered

    @model_validator(mode="after")
    def _tab_belongs_to_workspace(self) -> Self:
        if self.tab not in WORKSPACE_TABS[self.workspace]:
            raise ValueError(f"tab {self.tab} is not part of the {self.workspace} workspace")
        if (self.role is ChatRole.ASSISTANT) != (self.reply_to is not None):
            raise ValueError("an answer names the question it replies to; a question replies to nothing")
        return self
