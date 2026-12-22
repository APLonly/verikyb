"""Chat history: one thread per request, workspace and tab, kept in Postgres for good.

Every question an analyst asks and every answer are kept, never deleted: they are the conversation,
and the record QA reviews and any later model training reads. A question has at most one answer,
which the database itself enforces, so a browser that reconnects, or two answers racing, can never
store a second one.
"""

from collections.abc import Iterator

from sqlalchemy import Engine, Select, insert, select
from sqlalchemy.exc import IntegrityError

from verikyb.db.engine import at_once
from verikyb.db.schema import chat_messages
from verikyb.models import ChatMessage, Tab, Workspace

ONE_ANSWER_INDEX = "chat_one_answer"


class AlreadyAnsweredError(Exception):
    """The question has an answer stored already."""


class ChatHistory:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def add(self, message: ChatMessage) -> None:
        row = {
            "message_id": message.message_id,
            "request_id": message.request_id,
            "workspace": message.workspace,
            "tab": message.tab,
            "role": message.role,
            "user_id": message.user_id,
            "reply_to": message.reply_to,
            "created_at": message.created_at,
            "content": message.content,
            "evidence_ids": message.evidence_ids,
            "message": message.model_dump(mode="json"),
        }
        try:
            with at_once(self._engine) as connection:
                connection.execute(insert(chat_messages).values(**row))
        except IntegrityError as error:
            if message.reply_to is not None and ONE_ANSWER_INDEX in str(error.orig):
                raise AlreadyAnsweredError(f"{message.reply_to} is answered already") from error
            raise

    def thread(self, request_id: str, workspace: Workspace, tab: Tab) -> list[ChatMessage]:
        """The thread's messages in the order they were added."""
        query = _messages().where(chat_messages.c.request_id == request_id, chat_messages.c.workspace == workspace, chat_messages.c.tab == tab).order_by(chat_messages.c.created_at, chat_messages.c.seq)  # the same moment: the order added
        return list(self._read(query))

    def get(self, message_id: str) -> ChatMessage | None:
        return next(self._read(_messages().where(chat_messages.c.message_id == message_id)), None)

    def answer_to(self, question_id: str) -> ChatMessage | None:
        return next(self._read(_messages().where(chat_messages.c.reply_to == question_id)), None)

    def close(self) -> None:
        """Nothing to close: the engine belongs to whoever opened it."""

    def _read(self, query: Select[tuple[dict[str, object]]]) -> Iterator[ChatMessage]:
        with at_once(self._engine) as connection:
            rows = connection.execute(query).scalars().all()
        return (ChatMessage.model_validate(row) for row in rows)


def _messages() -> Select[tuple[dict[str, object]]]:
    return select(chat_messages.c.message)
