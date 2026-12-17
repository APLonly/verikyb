"""Runs requests in the background, so the call that starts a run returns at once.

Demo mode runs each request as an asyncio task inside the API process: a restart loses the runs
in progress, and their checkpoints let them be run again. One run per request at a time.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from verikyb.agents.runner import WrongStepError

logger = logging.getLogger(__name__)
Work = Callable[[], Awaitable[object]]


class Worker:
    def __init__(self) -> None:
        # The event loop keeps only a weak reference to a task: this holds each run until it ends.
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def submit(self, request_id: str, work: Work) -> None:
        if self.is_running(request_id):
            raise WrongStepError(f"the agents are already working on {request_id}")
        task = asyncio.create_task(self._run(request_id, work), name=f"run {request_id}")
        self._tasks[request_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(request_id, None))

    def is_running(self, request_id: str) -> bool:
        return request_id in self._tasks

    async def stop(self) -> None:
        """At shutdown: cancel the runs still going and wait for them to end."""
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, request_id: str, work: Work) -> None:
        try:
            await work()
        except Exception:
            # The runner records a failed step itself; this is anything that escaped it.
            logger.exception("the background run of %s failed", request_id)
