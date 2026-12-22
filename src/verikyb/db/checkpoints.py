"""The pipeline's checkpoints in Postgres: every request is a LangGraph thread, so a request paused in
one process is resumed from its checkpoint in another.

LangGraph's own async checkpointer needs psycopg's async mode, which cannot run on the event loop
Windows uses by default (uvicorn's, the test client's, `asyncio.run`'s). This one is the sync
checkpointer with each async method run in a worker thread: the same tables and the same
queries, on any event loop, and a slow database never blocks the loop.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager, nullcontext
from typing import Any

from langgraph.checkpoint.base import CheckpointTuple
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.base import SerializerProtocol
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from verikyb.db.engine import KEEPALIVE, conninfo
from verikyb.settings import Settings

_SET_UP: set[str] = set()  # databases whose checkpoint tables this process has created or checked


class ThreadedPostgresSaver(PostgresSaver):
    """`PostgresSaver` for async callers. Each call takes a connection of its own from the pool, so
    the lock the sync checkpointer holds around every call, for those who share one connection, is
    not needed: with it, one request's run made every page wait for its writes."""

    def __init__(self, pool: ConnectionPool[Any], serde: SerializerProtocol) -> None:
        super().__init__(pool, serde=serde)
        self.lock = nullcontext()  # type: ignore[assignment]

    async def aget_tuple(self, *args: Any, **kwargs: Any) -> CheckpointTuple | None:
        return await asyncio.to_thread(self.get_tuple, *args, **kwargs)

    async def alist(self, *args: Any, **kwargs: Any) -> AsyncIterator[CheckpointTuple]:
        for item in await asyncio.to_thread(lambda: list(self.list(*args, **kwargs))):
            yield item

    async def aput(self, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(self.put, *args, **kwargs)

    async def aput_writes(self, *args: Any, **kwargs: Any) -> None:
        await asyncio.to_thread(self.put_writes, *args, **kwargs)

    async def adelete_thread(self, *args: Any, **kwargs: Any) -> None:
        await asyncio.to_thread(self.delete_thread, *args, **kwargs)

    async def aprune(self, *args: Any, **kwargs: Any) -> None:
        await asyncio.to_thread(self.prune, *args, **kwargs)

    async def aget_delta_channel_history(self, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(self.get_delta_channel_history, *args, **kwargs)


@contextmanager
def open_checkpointer(settings: Settings, serde: SerializerProtocol) -> Iterator[ThreadedPostgresSaver]:
    """The checkpointer on its own small pool (psycopg directly: LangGraph does not use SQLAlchemy).
    Its tables are created or brought up to date once per process. Prepared statements are off,
    as for the engine, so a pooler in transaction mode works."""
    info = conninfo(settings)
    pool = ConnectionPool(info, min_size=min(2, settings.db_pool_size), max_size=settings.db_pool_size, kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row, **KEEPALIVE}, open=True)
    try:
        saver = ThreadedPostgresSaver(pool, serde)
        if info not in _SET_UP:
            saver.setup()
            _SET_UP.add(info)
        yield saver
    finally:
        pool.close()
