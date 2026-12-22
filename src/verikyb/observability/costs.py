"""What one run of the agents uses, and the budget it must stay within.

A run puts a `RunUsage` in a context variable; the LLM gateway and the toolbox charge each call to
it. Past the budget a call is refused as if the model or the source were unavailable, so every step
degrades the way it already does (it falls back to code, or records the source as unavailable)
instead of failing the run, and the reason ("the run's budget of 150 tool calls is spent") reaches
the case's list of what could not be done. A run that outlasts its time is stopped, and can be run
again from where it stopped.

The budget counts LLM calls as well as tokens: a provider that reports no usage would otherwise
never reach the token budget. Before each call the gateway estimates the prompt's tokens, and a call
that would pass the token budget is refused, so a run does not overshoot by a whole call (a long
document can be tens of thousands of tokens); near the budget, the answer's length is capped to
what is left. Calls outside a run, such as the chat's, are not charged here.
"""

import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from verikyb.config import Budgets


@dataclass
class RunUsage:
    budget: Budgets
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    unreported_calls: int = 0  # calls whose provider reported no token usage
    cost_usd: float = 0.0
    unpriced_calls: int = 0  # calls whose cost is unknown: the total is a floor, not the cost
    tools: list[str] = field(default_factory=list)  # MCP tools called, in order
    started: float = field(default_factory=time.monotonic)
    steps: dict[str, float] = field(default_factory=dict)  # step -> seconds, in the order they finished

    def llm_refusal(self, estimate: int = 0) -> str | None:
        """Why the run may not make a model call whose prompt is about `estimate` tokens, or None."""
        if self.tokens_left() <= 0:
            return f"the run's budget of {self.budget.run_tokens:,} tokens is spent"
        if self.llm_calls >= self.budget.run_llm_calls:
            return f"the run's budget of {self.budget.run_llm_calls} model calls is spent"
        if estimate >= self.tokens_left():
            return f"a call of about {estimate:,} tokens would pass the run's budget of {self.budget.run_tokens:,} tokens ({self.tokens_left():,} left)"
        return None

    def finished(self, step: str) -> None:
        """A step has ended: it took the time since the one before it."""
        if not step.startswith("__"):
            self.steps[step] = round(time.monotonic() - self.started - sum(self.steps.values()), 2)

    def tokens_left(self) -> int:
        return self.budget.run_tokens - self.input_tokens - self.output_tokens

    def tool_refusal(self) -> str | None:
        if len(self.tools) >= self.budget.run_tool_calls:
            return f"the run's budget of {self.budget.run_tool_calls} tool calls is spent"
        return None

    def add_llm(self, input_tokens: int | None, output_tokens: int | None, cost: float | None) -> None:
        self.llm_calls += 1
        self.input_tokens += input_tokens or 0
        self.output_tokens += output_tokens or 0
        self.unreported_calls += input_tokens is None and output_tokens is None
        self.cost_usd += cost or 0.0
        self.unpriced_calls += cost is None

    def summary(self) -> dict[str, Any]:
        """What the audit log keeps: unknown costs and token counts are counted, never shown as 0."""
        return {
            "seconds": round(time.monotonic() - self.started, 2),
            "llm_calls": self.llm_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "calls_without_token_counts": self.unreported_calls,
            "cost_usd": round(self.cost_usd, 6),
            "calls_without_cost": self.unpriced_calls,
            "tool_calls": len(self.tools),
            "tools": self.tools,
            "steps": self.steps,
        }


RUN_USAGE: ContextVar[RunUsage | None] = ContextVar("run_usage", default=None)
