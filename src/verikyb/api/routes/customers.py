"""The customer workspace's computed views of a request: the corporate profile and the
concentration measures, both worked out in code from the case (see their modules)."""

from fastapi import APIRouter

from verikyb.agents.runner import Pipeline
from verikyb.api.dependencies import Anyone, PipelineDep
from verikyb.api.schemas import ErrorResponse
from verikyb.case import CaseState
from verikyb.finance.concentration import Concentration, concentration
from verikyb.graph.profile import Profile, profile

router = APIRouter(
    tags=["customers"],
    responses={
        401: {"model": ErrorResponse, "description": "No valid API token (when one is set), or no user or persona given"},
        403: {"model": ErrorResponse, "description": "The persona may not do this"},
        404: {"model": ErrorResponse, "description": "No request has this ID"},
    },
)


@router.get("/requests/{request_id}/profile", summary="The customer's ownership hierarchy and officers, each with its evidence")
async def get_profile(_: Anyone, request_id: str, pipeline: PipelineDep) -> Profile:
    """Empty while the company is not identified in the registers: nothing is guessed."""
    return profile((await pipeline.load(request_id)).case)


@router.get("/requests/{request_id}/concentration", summary="Ownership, geography, sector and portfolio concentration")
async def get_concentration(_: Anyone, request_id: str, pipeline: PipelineDep) -> Concentration:
    """Ownership HHI as a range (registries disclose bands); the countries of the group, its
    owners and officers, FATF-marked; the activity codes; and how much of the workbench shares the
    group, each sector and the country."""
    return await concentration_of(pipeline, (await pipeline.load(request_id)).case)


async def concentration_of(pipeline: Pipeline, case: CaseState) -> Concentration:
    """The portfolio measures compare the case with every request in the workbench."""
    return concentration(case, await pipeline.portfolio(), pipeline.deps.high_risk)
