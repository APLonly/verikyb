"""Chat history: one conversation per person and request, kept in Postgres for good.

Whoever asks sees their own questions with the answers to them, on every tab of both workspaces, and
nobody else's. Every question and every answer are kept, never deleted: they are the conversation,
and the record QA reviews and any later model training reads. A question has at most one answer,
which the database itself enforces, so a browser that reconnects, or two answers racing, can never
store a second one.
"""

from collections.abc import Iterator

from sqlalchemy import Engine, Select, func, insert, select
from sqlalchemy.exc import IntegrityError

from verikyb.db.engine import at_once
from verikyb.db.schema import chat_messages
from verikyb.models import ChatMessage, ChatRole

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

    def thread(self, request_id: str, user_id: str) -> list[ChatMessage]:
        """What this person asked about the request, on any tab, and the answers, in the order they
        were added."""
        message, asked = chat_messages.c, chat_messages.alias().c
        theirs = select(asked.message_id).where(asked.request_id == request_id, asked.role == ChatRole.USER, asked.user_id == user_id)
        question = func.coalesce(message.reply_to, message.message_id)  # an answer's question, or the question itself
        return list(self._read(_messages().where(message.request_id == request_id, question.in_(theirs)).order_by(message.created_at, message.seq)))  # the same moment: the order added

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
