"""What the API returns, beyond the domain models themselves."""

from typing import Literal

from verikyb.case import CaseView
from verikyb.models import DomainModel


class HealthResponse(DomainModel):
    status: Literal["ok"]
    version: str


class RequestDetail(CaseView):
    """One request as the workspace pages show it: the case, what it waits for, the error it
    stopped on, and whether the agents are working on it right now."""

    running: bool
