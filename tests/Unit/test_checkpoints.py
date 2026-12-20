"""The checkpointer: a graph's state saved in Postgres from the event loop Windows uses by default,
read back after a restart, with its history, and paused and resumed across the two."""

from typing import TypedDict

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from verikyb.agents.graph import checkpoint_serializer
from verikyb.db.checkpoints import open_checkpointer
from verikyb.settings import Settings


class State(TypedDict):
    steps: list[str]


def _graph() -> StateGraph[State]:
    def first(state: State) -> State:
        return {"steps": [*state["steps"], "first"]}

    def review(state: State) -> State:
        answer = interrupt("approve?")  # a pause for a person, as human review is
        return {"steps": [*state["steps"], f"review:{answer}"]}

    graph = StateGraph(State)
    graph.add_node("first", first)
    graph.add_node("review", review)
    graph.add_edge(START, "first")
    graph.add_edge("first", "review")
    graph.add_edge("review", END)
    return graph


@pytest.mark.anyio
async def test_a_paused_run_is_resumed_by_another_process() -> None:
    config = {"configurable": {"thread_id": "KYB-01"}}
    with open_checkpointer(Settings(), checkpoint_serializer()) as saver:
        await _graph().compile(checkpointer=saver).ainvoke({"steps": []}, config)  # type: ignore[arg-type]

    with open_checkpointer(Settings(), checkpoint_serializer()) as restarted:  # a new pool: as after a restart
        app = _graph().compile(checkpointer=restarted)
        paused = await app.aget_state(config)  # type: ignore[arg-type]
        assert paused.values == {"steps": ["first"]}
        assert paused.next == ("review",)

        done = await app.ainvoke(Command(resume="yes"), config)  # type: ignore[arg-type]
        history = [snapshot async for snapshot in app.aget_state_history(config)]  # type: ignore[arg-type]

    assert done == {"steps": ["first", "review:yes"]}
    assert len(history) >= 3  # every step's checkpoint is kept, newest first
    assert history[0].values == done


@pytest.mark.anyio
async def test_threads_are_kept_apart() -> None:
    with open_checkpointer(Settings(), checkpoint_serializer()) as saver:
        app = _graph().compile(checkpointer=saver)
        await app.ainvoke({"steps": []}, {"configurable": {"thread_id": "KYB-01"}})  # type: ignore[arg-type]

        other = await app.aget_state({"configurable": {"thread_id": "KYB-02"}})  # type: ignore[arg-type]

    assert other.values == {}
