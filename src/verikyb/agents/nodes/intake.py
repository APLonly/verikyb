"""Intake: the request is accepted and the agents start work."""

import asyncio
from typing import Any

from verikyb.agents.deps import Deps
from verikyb.case import CaseState
from verikyb.models import RequestStatus


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    """Moves the request to "agents running", recorded in the audit log as its creator's step."""
    request = case.request
    await asyncio.to_thread(deps.audit.record, request.request_id, request.created_by, request.created_as, "status_changed", target="status", old_value=request.status, new_value=RequestStatus.AGENTS_RUNNING)
    return {"request": request.model_copy(update={"status": RequestStatus.AGENTS_RUNNING})}
