"""KYB requests: create one with its documents, list them, read one, follow its run live; and
everything a person does to a paused request, each checked before the graph is resumed and
audited (an action the request is not waiting for gets 409)."""

import asyncio
import re
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response, StreamingResponse
from pydantic import ValidationError

from verikyb.agents.graph import HUMAN_REVIEW
from verikyb.agents.runner import CONFIRM_ENTITY, SECOND_REVIEW, NotFoundError, WrongStepError, check_entity_choice
from verikyb.api.dependencies import Analyst, Anyone, PipelineDep, Reviewer, SettingsDep, WorkerDep
from verikyb.api.schemas import AnswerEdit, CompanyNumber, CustomerName, DecisionForm, EntityChoice, ErrorResponse, FlagClearing, Jurisdiction, QuestionView, RequestDetail, RequestList, SecondReviewForm
from verikyb.case import CaseState, CaseView, HumanReviewPause, SecondReviewPause
from verikyb.models import AuditEvent, Decision, RequestStatus, RiskLevel
from verikyb.reports.pdf import report_pdf
from verikyb.reports.render import ReportView, report_view

# The first bytes each accepted document type starts with: the extension alone is not trusted.
SIGNATURES = {".pdf": b"%PDF", ".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff"}
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse, "description": "No request has this ID"}}
WRONG_STEP: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse, "description": "The request is not waiting for this, or is being changed"}}

router = APIRouter(
    tags=["requests"],
    responses={
        401: {"model": ErrorResponse, "description": "No valid API token (when one is set), or no user or persona given"},
        403: {"model": ErrorResponse, "description": "The persona may not do this"},
    },
)


@router.get("/questionnaire", summary="The KYB questionnaire's questions, in order")
async def questionnaire(_: Anyone, pipeline: PipelineDep) -> list[QuestionView]:
    return [QuestionView.of(question) for question in pipeline.deps.questionnaire.questions]


@router.get("/requests", summary="List requests, newest first, with optional filters")
async def list_requests(
    _: Anyone,
    pipeline: PipelineDep,
    status: RequestStatus | None = None,
    risk_tier: RiskLevel | None = None,
    assignee: str | None = None,
    q: Annotated[str | None, Query(description="Text in the request ID, customer name or company number, in any case")] = None,
) -> RequestList:
    """Filters combine: a request is listed only if it matches every one given. A request the
    rules have not rated yet has no risk tier, so a risk-tier filter leaves it out."""
    text = (q or "").strip().casefold()
    return RequestList(requests=[r for r in await pipeline.requests() if (status is None or r.status is status) and (risk_tier is None or r.risk_tier is risk_tier) and (assignee is None or r.assignee == assignee) and text in f"{r.request_id} {r.customer_name} {r.company_number or ''}".casefold()])


@router.post(
    "/requests",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Create a request and start the agents on it",
    responses={
        413: {"model": ErrorResponse, "description": "A document is larger than the upload limit"},
        415: {"model": ErrorResponse, "description": "A document is not a PDF, PNG or JPEG"},
    },
)
async def create_request(
    actor: Analyst,
    pipeline: PipelineDep,
    worker: WorkerDep,
    settings: SettingsDep,
    customer_name: Annotated[CustomerName, Form(description="As the customer gave it")],
    jurisdiction: Annotated[Jurisdiction, Form()],
    company_number: Annotated[CompanyNumber | None, Form(description="If known: letters and digits")] = None,
    documents: Annotated[list[UploadFile], File(description="PDF, PNG or JPEG, each within the upload limit")] = [],  # noqa: B006 - FastAPI copies defaults
) -> RequestDetail:
    """Answers at once, while the agents work in the background. Every document is checked
    before anything is created, so a refused upload leaves no request behind."""
    uploads = [await _checked(document, settings.max_upload_mb) for document in documents]
    request = await asyncio.to_thread(pipeline.create, customer_name, jurisdiction, company_number or None, actor.user_id, actor.persona)
    folder = settings.state_dir / "uploads" / request.request_id
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, (_, data) in zip(_unique([name for name, _ in uploads]), uploads, strict=True):
        (folder / name).write_bytes(data)
        paths.append(str(folder / name))
    worker.submit(request.request_id, lambda progress: pipeline.run(request, paths, progress))
    return _detail(CaseView(case=CaseState(request=request), waiting_for=None), running=True)


@router.get("/requests/{request_id}", summary="One request: its case, what it waits for, and whether it is running", responses=NOT_FOUND)
async def get_request(_: Anyone, request_id: str, pipeline: PipelineDep, worker: WorkerDep) -> RequestDetail:
    return _detail(await pipeline.load(request_id), running=worker.is_running(request_id))


@router.get(
    "/requests/{request_id}/events",
    summary="Follow a request live: what the agents are doing, each finished step, then one done event",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}, "description": "Server-sent events, each a ProgressEvent as JSON"}, **NOT_FOUND},
)
async def events(_: Anyone, request_id: str, pipeline: PipelineDep, worker: WorkerDep) -> StreamingResponse:
    """`event: start` as a step begins, `event: doing` for what it does (the source it asks, the model
    it calls and how full its context is) and `event: step` as it finishes, those already past first
    for a page opened mid-run; then `event: done`, whose outcome says how the run ended, and the stream closes.
    With no run going, the stream is just the done event for the request as it is now."""
    await pipeline.load(request_id)  # 404 for an unknown request, before the stream opens

    async def stream() -> AsyncIterator[str]:
        async for event in worker.events(request_id):
            yield f"event: {event.kind}\ndata: {event.model_dump_json()}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.put("/requests/{request_id}/answers/{question_id}", summary="Correct a questionnaire answer, with the reason", responses=NOT_FOUND | WRONG_STEP)
async def edit_answer(actor: Analyst, request_id: str, question_id: str, edit: AnswerEdit, pipeline: PipelineDep, worker: WorkerDep) -> RequestDetail:
    """While the request waits for review. Any question can be answered, also one the agents left
    unanswered. The new answer cites no evidence (the old evidence backed the old value); the
    old value, the new one and the reason go to the audit log. 404 for a question the
    questionnaire does not have; 422 for a blank answer, one that does not fit the question's type,
    or one that changes nothing."""
    async with worker.acting_on(request_id):
        view = await pipeline.edit_answer(request_id, question_id, edit.value, edit.reason, actor.user_id, actor.persona)
    return _detail(view, running=False)


@router.post("/requests/{request_id}/decision", summary="Decide on a request waiting for review", responses=NOT_FOUND | WRONG_STEP)
async def decide(actor: Reviewer, request_id: str, form: DecisionForm, pipeline: PipelineDep, worker: WorkerDep) -> RequestDetail:
    """The decision is checked against the review rules first, so a broken rule gets a clear 422
    (overriding the suggested risk level needs a reason) and the request still waits for review.
    A high-risk approval then waits for a second reviewer; anything else is submitted."""
    async with worker.acting_on(request_id):
        view = await pipeline.expect(request_id, HUMAN_REVIEW)
        assert isinstance(view.waiting_for, HumanReviewPause)
        answer = {**form.model_dump(), "decided_by": actor.user_id, "decided_as": actor.persona}
        try:  # against the level the node suggests, which is high when the rules set none
            Decision.model_validate({**answer, "request_id": request_id, "suggested_risk_level": view.waiting_for.suggested_risk_level, "decided_at": datetime.now(UTC)})
        except ValidationError as error:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "; ".join(e["msg"].removeprefix("Value error, ") for e in error.errors())) from error
        view = await pipeline.resume(request_id, HUMAN_REVIEW, answer)
    _refused(view)
    return _detail(view, running=False)


@router.post("/requests/{request_id}/second-review", summary="Sign off a high-risk approval, or send it back", responses=NOT_FOUND | WRONG_STEP)
async def second_review(actor: Reviewer, request_id: str, form: SecondReviewForm, pipeline: PipelineDep, worker: WorkerDep) -> RequestDetail:
    """By a reviewer other than the one who decided (409 for the same person). Signed off, the
    decision is submitted; sent back, with a reason, the request waits for a new review."""
    async with worker.acting_on(request_id):
        view = await pipeline.expect(request_id, SECOND_REVIEW)
        assert isinstance(view.waiting_for, SecondReviewPause)
        if view.waiting_for.first_reviewer == actor.user_id:
            raise HTTPException(status.HTTP_409_CONFLICT, "the second reviewer must be a different person")
        view = await pipeline.resume(request_id, SECOND_REVIEW, {"reviewer": actor.user_id, "persona": actor.persona, **form.model_dump(exclude_none=True)})
    _refused(view)
    return _detail(view, running=False)


@router.post("/requests/{request_id}/flags/{flag_id}/clear", summary="Clear a risk flag that does not apply, with the reason", responses=NOT_FOUND | WRONG_STEP)
async def clear_flag(actor: Reviewer, request_id: str, flag_id: str, form: FlagClearing, pipeline: PipelineDep, worker: WorkerDep) -> RequestDetail:
    """While the request waits for review; 404 for a flag that is not open. The suggested risk
    level stays as the rules set it: deciding on a lower one is an override, with its reason."""
    async with worker.acting_on(request_id):
        view = await pipeline.clear_flag(request_id, flag_id, form.reason, actor.user_id, actor.persona)
    return _detail(view, running=False)


@router.post("/requests/{request_id}/entity", status_code=status.HTTP_202_ACCEPTED, summary="Confirm which company the customer is", responses=NOT_FOUND | WRONG_STEP)
async def confirm_entity(actor: Analyst, request_id: str, choice: EntityChoice, pipeline: PipelineDep, worker: WorkerDep) -> RequestDetail:
    """One of the companies offered, or null for none of them (the company is then not found).
    422 for a number that was not offered. The agents carry on in the background: follow them
    at /requests/{id}/events."""
    view = await pipeline.expect(request_id, CONFIRM_ENTITY)
    check_entity_choice(view, choice.company_number)  # here too, so the 422 comes before the 202
    worker.submit(request_id, lambda progress: pipeline.confirm_entity(request_id, choice.company_number, actor.user_id, progress, persona=actor.persona))
    return _detail(view, running=True)


@router.post("/requests/{request_id}/retry", status_code=status.HTTP_202_ACCEPTED, summary="Run a stopped request again, from where it stopped", responses=NOT_FOUND | WRONG_STEP)
async def retry(actor: Analyst, request_id: str, pipeline: PipelineDep, worker: WorkerDep) -> RequestDetail:
    """For a run that stopped on an error, or before it finished (the API was stopped mid-run);
    409 for one paused for a person, decided, or running. Follow it at /requests/{id}/events."""
    if worker.is_running(request_id):
        raise WrongStepError(f"the agents are already working on {request_id}")
    view = await pipeline.expect_stopped(request_id)
    worker.submit(request_id, lambda progress: pipeline.retry(request_id, progress))
    await asyncio.to_thread(pipeline.deps.audit.record, request_id, actor.user_id, actor.persona, "run_retried", target=view.failed.step if view.failed else None)
    return _detail(view, running=True)


@router.get("/requests/{request_id}/audit", summary="The request's audit trail, oldest first", responses=NOT_FOUND)
async def audit(_: Anyone, request_id: str, pipeline: PipelineDep) -> list[AuditEvent]:
    events = await asyncio.to_thread(pipeline.deps.audit.events, request_id)
    if not events:  # every request has at least its creation
        raise NotFoundError(f"no request {request_id}")
    return events


@router.get("/requests/{request_id}/report", summary="The due diligence report, as the page shows it", responses=NOT_FOUND)
async def report(_: Anyone, request_id: str, pipeline: PipelineDep) -> ReportView:
    """Before the agents write it, `written` is false and `not_written` says why."""
    return report_view(await pipeline.load(request_id), pipeline.deps.questionnaire)


@router.get(
    "/requests/{request_id}/report.pdf",
    summary="The due diligence report as a PDF",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}, "description": "Named a draft until the decision is submitted"}, **NOT_FOUND, **WRONG_STEP},
)
async def report_as_pdf(_: Anyone, request_id: str, pipeline: PipelineDep) -> Response:
    """The same content as /report, as a download named like KYB-01-due-diligence-v2-draft.pdf.
    409 before the report is written."""
    view = report_view(await pipeline.load(request_id), pipeline.deps.questionnaire)
    if not view.written:
        raise HTTPException(status.HTTP_409_CONFLICT, view.not_written)
    return Response(report_pdf(view), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{view.filename}"'})


def _refused(view: CaseView) -> None:
    """422 if the graph asked again with an error: it checks every answer itself, as it never
    trusts its caller, and a rule the API did not check first must still reach the person."""
    error = getattr(view.waiting_for, "error", None)
    if error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, error)


def _detail(view: CaseView, *, running: bool) -> RequestDetail:
    return RequestDetail(case=view.case, waiting_for=view.waiting_for, failed=view.failed, running=running)


async def _checked(upload: UploadFile, limit_mb: float) -> tuple[str, bytes]:
    """A safe file name and the content, if it is a PDF, PNG or JPEG within the size limit.

    Only the last part of the name is kept and any character but letters, digits, `.`, `_` and `-`
    becomes `_`, so a name cannot reach outside the request's folder. No more than the limit
    (and one byte) is read, so an oversized file is refused without being held in memory.
    """
    name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(upload.filename or "").name)
    limit = int(limit_mb * 1024 * 1024)
    data = await upload.read(limit + 1)
    signature = SIGNATURES.get(Path(name).suffix.lower())
    if signature is None or not data.startswith(signature):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"{name or 'a document without a name'}: only PDF, PNG and JPEG documents are accepted")
    if len(data) > limit:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"{name} is larger than {limit_mb:g} MB")
    return name, data


def _unique(names: Iterable[str]) -> list[str]:
    """The names, with a number added to a repeated one (statement.pdf, statement-2.pdf), so two
    different documents with one name are both kept."""
    taken: set[str] = set()
    unique = []
    for name in names:
        stem, suffix = Path(name).stem, Path(name).suffix
        candidate, n = name, 1
        while candidate.casefold() in taken:  # Windows file names ignore case
            n += 1
            candidate = f"{stem}-{n}{suffix}"
        taken.add(candidate.casefold())
        unique.append(candidate)
    return unique
