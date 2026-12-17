"""KYB requests: create one with its documents, list them, read one, follow its run live."""

import re
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import StreamingResponse

from verikyb.api.dependencies import Analyst, Anyone, PipelineDep, SettingsDep, WorkerDep
from verikyb.api.schemas import CompanyNumber, CustomerName, ErrorResponse, Jurisdiction, QuestionView, RequestDetail, RequestList
from verikyb.case import CaseState, CaseView
from verikyb.models import RequestStatus, RiskLevel

# The first bytes each accepted document type starts with: the extension alone is not trusted.
SIGNATURES = {".pdf": b"%PDF", ".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff"}
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse, "description": "No request has this ID"}}

router = APIRouter(
    tags=["requests"],
    responses={
        401: {"model": ErrorResponse, "description": "No user or persona given"},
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
    request = pipeline.create(customer_name, jurisdiction, company_number or None, actor.user_id)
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
    summary="Follow a request live: each finished step, then one done event",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}, "description": "Server-sent events, each a ProgressEvent as JSON"}, **NOT_FOUND},
)
async def events(_: Anyone, request_id: str, pipeline: PipelineDep, worker: WorkerDep) -> StreamingResponse:
    """`event: step` for each step as it finishes (those already done first, for a page opened
    mid-run), then `event: done`, whose outcome says how the run ended, and the stream closes.
    With no run going, the stream is just the done event for the request as it is now."""
    await pipeline.load(request_id)  # 404 for an unknown request, before the stream opens

    async def stream() -> AsyncIterator[str]:
        async for event in worker.events(request_id):
            yield f"event: {event.kind}\ndata: {event.model_dump_json()}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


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
