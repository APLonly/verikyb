"""Which model routes are worth trying, learnt from the calls made.

A route that just failed for a reason that will not pass at once is left to rest: a provider that
refused the API key would refuse it again for every model behind that key, one that cannot be reached
is as far away for all of them, and each attempt keeps a person waiting. Meanwhile the calls go to the
next route, or fail at once with the same reason.
"""

import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime

import httpx
import openai

from verikyb.models import DomainModel

REFUSED_REST, DOWN_REST, BUSY_REST = 300.0, 60.0, 20.0  # seconds
KEY = re.compile(r"\b[a-z]{2,4}[-_][A-Za-z0-9*_-]{6,}")  # some providers repeat the key they refuse


class ModelStatus(DomainModel):
    """Whether the language models answer, by the last call made."""

    working: bool | None  # None: no call has been made since this process started
    problem: str | None = None  # why the last call failed, when it did
    at: datetime | None = None  # when that call was


class ModelCheck(DomainModel):
    """One task's model, asked a trivial question now."""

    task: str
    model: str | None = None  # the one that answered
    seconds: float
    problem: str | None = None


class RouteHealth:
    def __init__(self, accounts: dict[str, str], local: frozenset[str] = frozenset()) -> None:
        self._accounts = accounts  # route -> the provider account it uses: its address and key, as the config names them
        self._local = local  # the routes to a server of one's own
        self._resting: dict[str, tuple[float, str]] = {}  # route or account -> (until, why)
        self.status = ModelStatus(working=None)

    def resting(self, route: str) -> str | None:
        """Why the route is not tried now, or None when it may be."""
        for name in (route, self._accounts[route]):
            until, why = self._resting.get(name, (0.0, ""))
            if time.monotonic() < until:
                return why
        return None

    def failed(self, route: str, error: Exception) -> str:
        """Lets the route rest for as long as the failure is likely to last; returns why it failed."""
        why, seconds, whole_account = _explained(error)
        if whole_account and route in self._local:  # it is not running: a network comes back by itself, this only when someone starts it
            seconds = REFUSED_REST
        if seconds:
            self._resting[self._accounts[route] if whole_account else route] = (time.monotonic() + seconds, why)
        return why

    def note(self, problem: str | None) -> None:
        """How the last call ended: answered, or not and why."""
        self.status = ModelStatus(working=problem is None, problem=problem, at=datetime.now(UTC))

    def forget(self) -> None:
        """Every route may be tried again: someone has fixed something, and asks to see."""
        self._resting.clear()


def passing(error: Exception) -> bool:
    """A failure the same request may well not meet a moment later. Not a model too slow to answer: the
    next one is asked, rather than this one again for as long."""
    if isinstance(error, openai.APITimeoutError):
        return False
    status = getattr(error, "status_code", None)
    return isinstance(error, openai.APIConnectionError) or status in (409, 425, 429) or (isinstance(status, int) and status >= 500)


def _explained(error: Exception) -> tuple[str, float, bool]:
    """Why a call failed, in words; how long to let the route rest; and whether every route on the
    same account would fail the same way."""
    status, said = getattr(error, "status_code", None), _said(error)
    detail = f" ({said})" if said else ""
    if any(isinstance(seen, httpx.ConnectError | httpx.ConnectTimeout) for seen in _chain(error)):  # first: LiteLLM reports it as a 500 or a time-out
        return "the model provider cannot be reached", DOWN_REST, True
    if status in (401, 403):
        return f"the model provider refused the API key{detail}", REFUSED_REST, True
    if status == 402:
        return f"the model provider account is out of credit{detail}", REFUSED_REST, True
    if status == 404:
        return f"the model provider does not have this model{detail}", REFUSED_REST, False
    if status == 429:
        return "the model provider is limiting how often it is called", BUSY_REST, False
    if isinstance(error, openai.APITimeoutError):
        return "the model did not answer in time", DOWN_REST, False
    if isinstance(error, openai.APIConnectionError):
        return "the model provider cannot be reached", DOWN_REST, False
    if isinstance(status, int) and status >= 500:
        return "the model provider had an error of its own", BUSY_REST, False
    return f"the call failed{detail or f' ({type(error).__name__})'}", 0.0, False


def _chain(error: BaseException | None) -> Iterator[BaseException]:
    """The error, then what it came from."""
    while error is not None:
        yield error
        error = error.__cause__ or error.__context__


def _said(error: BaseException) -> str:
    """The provider's own message, from the first error in the chain that carries its answer."""
    for seen in _chain(error):
        body = getattr(seen, "body", None)
        inner = body.get("error", body) if isinstance(body, dict) else None
        if isinstance(inner, dict) and inner.get("message"):
            return _short(str(inner["message"]))
        if isinstance(seen, httpx.HTTPStatusError):
            break
    found = re.search(r"Exception - (.+?)(?:\s+LiteLLM:|\n|$)", str(error))
    return _short(found.group(1)) if found else ""


def _short(message: str) -> str:
    return KEY.sub("the key", " ".join(message.split())).rstrip(". ")[:160]
