"""What the pipeline finishes behind people's backs never keeps it from closing."""

import asyncio
import threading
from typing import Any

from verikyb.agents.runner import Pipeline


def _ends(scenario: Any) -> bool:
    """Whether the scenario ends by itself: on an event loop in a thread of its own, since one that
    waits for ever holds its loop, and would hang the tests rather than fail one."""
    thread = threading.Thread(target=lambda: asyncio.run(scenario()), daemon=True)
    thread.start()
    thread.join(20)
    return not thread.is_alive()


def test_closing_ends_when_the_last_work_finished_that_very_moment() -> None:
    """The work is done, but what takes it off the list has yet to run: waiting for it must let the
    event loop get to that. `gather` on finished tasks does not, and the API hung at shutdown."""

    async def closing() -> None:
        pipeline = Pipeline(None, None, jurisdictions=())  # type: ignore[arg-type]

        async def summary() -> None: ...

        pipeline._in_background(summary())
        await asyncio.sleep(0)  # it runs and ends; its callbacks wait for the loop's next turn
        await pipeline.settled()
        assert not pipeline._later

    assert _ends(closing)


def test_closing_waits_for_work_that_starts_more_work() -> None:
    done: list[str] = []

    async def closing() -> None:
        pipeline = Pipeline(None, None, jurisdictions=())  # type: ignore[arg-type]

        async def second() -> None:
            await asyncio.sleep(0.01)
            done.append("second")

        async def first() -> None:
            await asyncio.sleep(0.01)
            pipeline._in_background(second())
            done.append("first")

        pipeline._in_background(first())
        await pipeline.settled()

    assert _ends(closing)
    assert done == ["first", "second"]


def test_work_that_fails_is_waited_for_and_never_raised_at_closing() -> None:
    async def closing() -> None:
        pipeline = Pipeline(None, None, jurisdictions=())  # type: ignore[arg-type]

        async def broken() -> None:
            raise RuntimeError("the database went away")

        pipeline._in_background(broken())
        await pipeline.settled()

    assert _ends(closing)
