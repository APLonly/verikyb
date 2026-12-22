"""The due diligence workspace: the request list, the new-request form with its documents, and
each request's tabs, every tab at its own URL.

Every page asks the API, acting as the signed-in user. The API validates every input and enforces
every persona rule; the pages only hide what the user's persona cannot do, and pass on the API's
reason when it refuses.
"""

import io
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import closing
from enum import StrEnum
from typing import Any, get_args

from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, send_file, stream_with_context, url_for
from flask.typing import ResponseReturnValue
from werkzeug.datastructures import MultiDict
from werkzeug.routing import BaseConverter

from verikyb.api.schemas import RUN_STEPS, Jurisdiction, RequestDetail
from verikyb.models import WORKSPACE_TABS, AuditEvent, DecisionOutcome, RequestStatus, RiskLevel, Tab, Workspace
from verikyb.web.api_client import ApiClient, ApiRejectedError, ApiUnavailableError, at_once
from verikyb.web.blueprints.chat import chat_panel
from verikyb.web.progress import RunView
from verikyb.web.sse import sse
from verikyb.web.users import require_sign_in, user_api

logger = logging.getLogger(__name__)
bp = Blueprint("due_diligence", __name__, url_prefix="/due-diligence")
bp.before_request(require_sign_in)

TABS = WORKSPACE_TABS[Workspace.DUE_DILIGENCE]
MAX_DOCUMENTS = 5  # per request; the API checks each one's type and size
JURISDICTIONS = {"GB": "United Kingdom", "IN": "India"}  # the registries the agents search, as the API's Jurisdiction lists them
FORM_FIELDS = ("customer_name", "company_number", "jurisdiction")
NONE_OF_THEM = "none"  # the entity form's choice for "not one of these companies"
assert tuple(JURISDICTIONS) == get_args(Jurisdiction), "the form offers exactly the jurisdictions the API accepts"


class RequestIdConverter(BaseConverter):
    """Matches request IDs only (KYB-01), so nothing else reaches the API as a path: any other
    URL is a 404 before a view runs."""

    regex = r"KYB-\d{2,}"


@bp.context_processor
def _choices() -> dict[str, Any]:
    """The drop-downs' options come from the models, never typed into the HTML; the jurisdictions
    are those this deployment offers (production has no India registry)."""
    offered = current_app.extensions["verikyb_settings"].jurisdictions
    jurisdictions = {code: name for code, name in JURISDICTIONS.items() if code in offered}
    return {"RequestStatus": RequestStatus, "RiskLevel": RiskLevel, "DecisionOutcome": DecisionOutcome, "jurisdictions": jurisdictions, "NONE_OF_THEM": NONE_OF_THEM}


@bp.get("/")
def index() -> str:
    """The list, newest first. Filters travel in the URL, so a filtered list can be bookmarked
    and shared; the API applies them. A status or risk tier the list does not know is not
    applied, and the page says so rather than showing a list that looks filtered but is not."""
    filters = {name: request.args.get(name, "").strip() for name in ("q", "status", "risk_tier", "assignee")}
    status, risk_tier = _choice(RequestStatus, filters["status"]), _choice(RiskLevel, filters["risk_tier"])
    ignored = [f"{name.replace('_', ' ')} {filters[name]!r}" for name, value in (("status", status), ("risk_tier", risk_tier)) if filters[name] and value is None]
    filters |= {"status": status or "", "risk_tier": risk_tier or ""}
    api = user_api()
    requests, analysts = at_once(lambda: api.requests(status=status, risk_tier=risk_tier, assignee=filters["assignee"] or None, q=filters["q"] or None), api.analysts)
    return render_template("due_diligence/index.html", requests=requests, filters=filters, ignored=ignored, assignees=_assignees(analysts, filters["assignee"]))


@bp.get("/new")
def new() -> str:
    return _new_form(MultiDict())


@bp.post("/")
def create() -> ResponseReturnValue:
    """Creates the request with its documents, then Post/Redirect/Get to its summary, where the
    agents' progress shows. Refused, the form comes back as it was typed, with the API's reason
    and its status code."""
    uploads = [file for file in request.files.getlist("documents") if file.filename]  # a form with no file chosen still sends one empty part
    limit = current_app.config["MAX_DOCUMENTS"]
    if len(uploads) > limit:
        return _new_form(request.form, f"Up to {limit} documents per request; {len(uploads)} were chosen."), 422
    documents = [(file.filename or "", file.read()) for file in uploads]
    try:
        detail = user_api().create_request(request.form.get("customer_name", ""), request.form.get("jurisdiction", ""), request.form.get("company_number", "").strip() or None, documents)
    except ApiRejectedError as error:
        kept = " The documents were not kept: choose them again." if documents else ""  # a browser never refills a file input
        return _new_form(request.form, error.reason + kept), error.status_code
    request_id = detail.case.request.request_id
    flash(f"{request_id} created with {_count(len(documents), 'document')}; the agents are working on it.", "success")
    return redirect(url_for(".workspace", request_id=request_id, tab=Tab.SUMMARY))


@bp.get("/<request_id:request_id>")
def request_home(request_id: str) -> ResponseReturnValue:
    """The bare request URL goes to its summary, so each tab has exactly one URL."""
    return redirect(url_for(".workspace", request_id=request_id, tab=Tab.SUMMARY))


@bp.get(f"/<request_id:request_id>/<any({', '.join(TABS)}):tab>")
def workspace(request_id: str, tab: str) -> str:
    """One request: the status in the header, the tabs, and this tab's content."""
    api = user_api()
    detail, chat = at_once(lambda: api.request(request_id), lambda: chat_panel(api, request_id, Workspace.DUE_DILIGENCE, Tab(tab)))
    context: dict[str, Any]
    if tab == Tab.SUMMARY:
        audit = api.audit(request_id)
        context = {"audit": audit, "run": last_run(audit)}
    elif tab == Tab.QUESTIONNAIRE:
        context = {"questions": api.questionnaire(), "answers": {answer.question_id: answer for answer in detail.case.answers}}
    else:
        context = {"report": api.report(request_id)}
    return render_template("due_diligence/workspace.html", detail=detail, tab=tab, tabs=TABS, chat=chat, **context)


@bp.route("/<request_id:request_id>/answers/<question_id>", methods=["PUT", "POST"])
def edit_answer(request_id: str, question_id: str) -> ResponseReturnValue:
    """An analyst's correction of one answer, with the reason. HTMX PUTs it and gets back only the
    row: saved, or with the API's reason and what was typed, so nothing has to be typed again.
    That row comes back with 200 either way, because HTMX swaps no error response, and the person
    would see nothing happen. (When no row can be drawn, the API being down, the page's own notice
    says so: see base.html.) Without JavaScript the form POSTs, and the page reloads at the row.

    The row is drawn from the request as it is after the attempt: a request that has moved on
    (decided, say) gets a row that no longer offers the form."""
    api = user_api()
    question = next((q for q in api.questionnaire() if q.id == question_id), None)
    if question is None:
        abort(404)  # before anything reaches the API
    value, reason = request.form.get("value", ""), request.form.get("reason", "")
    error = None
    try:
        detail = api.edit_answer(request_id, question_id, value, reason)
    except ApiRejectedError as refused:
        error, detail = refused.reason, api.request(request_id)
    if "HX-Request" not in request.headers:
        flash(f"Not saved: {error}" if error else f"Answer saved: {question.text}", "danger" if error else "success")
        return redirect(url_for(".workspace", request_id=request_id, tab=Tab.QUESTIONNAIRE, _anchor=f"answer-{question_id}"))
    answer = next((a for a in detail.case.answers if a.question_id == question_id), None)
    typed = {"value": value, "reason": reason} if error else None
    return render_template("due_diligence/_answer_row.html", detail=detail, question=question, answer=answer, error=error, typed=typed, saved=error is None)


# The decision panel's actions: each posts a plain form, then Post/Redirect/Get back to the tab it
# came from, with what happened, or the API's reason, as a message. The API checks every rule.


@bp.post("/<request_id:request_id>/decision")
def decide(request_id: str) -> ResponseReturnValue:
    """A reviewer's decision. A high-risk approval is not submitted: it waits for a second,
    different reviewer, and the message says so."""
    outcome, risk_level = _choice(DecisionOutcome, request.form.get("outcome", "")), _choice(RiskLevel, request.form.get("risk_level", ""))
    if outcome is None or risk_level is None:
        return _back(request_id, error="Choose an outcome and a risk level.")
    reason = request.form.get("override_reason", "").strip() or None
    return _act(request_id, lambda api: api.decide(request_id, outcome, risk_level, reason), _decided)


@bp.post("/<request_id:request_id>/second-review")
def second_review(request_id: str) -> ResponseReturnValue:
    """The second reviewer signs off the high-risk approval, or sends it back with a reason."""
    approve = request.form.get("approve") == "yes"
    reason = request.form.get("reason", "").strip() or None
    done = "Signed off: the decision is submitted." if approve else "Sent back: the request waits for a new review."
    return _act(request_id, lambda api: api.second_review(request_id, approve=approve, reason=reason), lambda _: done)


@bp.post("/<request_id:request_id>/flags/<flag_id>/clear")
def clear_flag(request_id: str, flag_id: str) -> ResponseReturnValue:
    reason = request.form.get("reason", "")
    return _act(request_id, lambda api: api.clear_flag(request_id, flag_id, reason), lambda _: "Flag cleared, with its reason. The suggested risk tier stays as the rules set it.")


@bp.post("/<request_id:request_id>/entity")
def confirm_entity(request_id: str) -> ResponseReturnValue:
    """The company the request is about, or none of those offered. "None" is its own choice,
    never what a missing field means: it tells the agents the company is not in the registers."""
    choice = request.form.get("company_number", "")
    if not choice:
        return _back(request_id, error="Choose one of the companies, or none of them.")
    number = None if choice == NONE_OF_THEM else choice
    done = "Company confirmed; the agents carry on." if number else "None of the companies confirmed; the agents carry on without a registry record."
    return _act(request_id, lambda api: api.confirm_entity(request_id, number), lambda _: done)


@bp.post("/<request_id:request_id>/retry")
def retry(request_id: str) -> ResponseReturnValue:
    return _act(request_id, lambda api: api.retry(request_id), lambda _: "Running again from where the run stopped.")


@bp.get("/<request_id:request_id>/report.pdf")
def report_pdf(request_id: str) -> Response:
    """The PDF, through the UI: the browser never talks to the API. Saved under the API's name
    for it (with -draft until the decision is submitted), and never cached: a draft changes."""
    content, filename = user_api().report_pdf(request_id)
    response = send_file(io.BytesIO(content), mimetype="application/pdf", as_attachment=True, download_name=filename)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/<request_id:request_id>/events")
def events(request_id: str) -> Response:
    """The run's progress as server-sent events of HTML: `progress` with the whole panel, drawn again
    at each event, then one `done` with how the run ended, on which the page closes the stream and
    refreshes once.

    The answer is always a stream that ends with `done`, also when the API refuses or breaks off:
    an error status, or a stream that ends without `done`, would make the browser reconnect, again
    and again, and the person would watch a list that never moves. Instead the last line says the
    live status was lost, and the refresh shows the request as it is."""
    api = user_api()  # before the generator: the client needs the signed-in user
    run = RunView()

    def lost(message: str) -> str:
        """The done event for a live status that broke off: the run itself may well carry on."""
        run.lost(f"{message} The agents may still be working; reload the page to check.")
        return _panel("done", run)

    def stream() -> Iterator[str]:
        try:
            # closing(): when the browser goes away, the stream from the API is closed with it.
            with closing(api.events(request_id)) as progress:
                for event in progress:
                    run.add(event)
                    yield _panel("done" if event.kind == "done" else "progress", run)
        except ApiRejectedError as error:
            yield lost(f"Live status refused: {error.reason}.")
        except ApiUnavailableError as error:
            logger.warning("live status of %s broke off: %s", request_id, error)
            yield lost("Live status lost: the API could not be reached.")
        except Exception:  # a streamed answer cannot become an error page; the browser must still get done
            logger.exception("live status of %s failed", request_id)
            yield lost("Live status failed.")

    return Response(stream_with_context(stream()), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _panel(name: str, run: RunView) -> str:
    """The progress panel as it is now, without blank lines, which would be empty data lines."""
    drawn = render_template("due_diligence/_run_progress.html", run=run)
    return sse(name, "\n".join(line.strip() for line in drawn.splitlines() if line.strip()))


def last_run(audit: list[AuditEvent]) -> dict[str, Any] | None:
    """What the agents' runs of this request did, from the usage each left in the audit trail: the
    steps and how long each took, over every run (one that paused for a person is two)."""
    runs = [json.loads(event.new_value) for event in audit if event.action == "run_usage" and event.new_value]
    steps = {step: seconds for run in runs for step, seconds in run.get("steps", {}).items() if step in RUN_STEPS}
    if not steps:
        return None
    totals = {name: sum(run.get(name, 0) for run in runs) for name in ("seconds", "llm_calls", "input_tokens", "output_tokens", "tool_calls", "cost_usd")}
    return {"steps": [(RUN_STEPS[step], steps.get(step)) for step in RUN_STEPS], "longest": max(steps.values()), **totals}


def _act(request_id: str, action: Callable[[ApiClient], RequestDetail], done: Callable[[RequestDetail], str]) -> ResponseReturnValue:
    """Runs a panel action as the signed-in user, says how it went, and goes back to the tab."""
    try:
        detail = action(user_api())
    except ApiRejectedError as error:
        return _back(request_id, error=error.reason)
    flash(done(detail), "success")
    return _back(request_id)


def _back(request_id: str, error: str | None = None) -> ResponseReturnValue:
    """To the tab the form came from: only a real tab, so the hidden field cannot send anyone elsewhere."""
    if error:
        flash(f"Not done: {error}", "danger")
    tab = request.form.get("tab", "")
    return redirect(url_for(".workspace", request_id=request_id, tab=tab if tab in TABS else Tab.SUMMARY))


def _decided(detail: RequestDetail) -> str:
    waiting = detail.waiting_for
    if waiting is not None and waiting.kind == "second_review":
        return f"Approval at {waiting.risk_level} risk recorded. It is not submitted yet: a second, different reviewer must sign it off."
    return "Decision submitted."


def _new_form(form: MultiDict[str, str], error: str | None = None) -> str:
    return render_template("due_diligence/new.html", form={name: form.get(name, "") for name in FORM_FIELDS}, error=error)


def _choice[E: StrEnum](kind: type[E], value: str) -> E | None:
    """The member a filter names, or None for an empty or unknown one."""
    try:
        return kind(value) if value else None
    except ValueError:
        return None


def _assignees(analysts: list[str], chosen: str) -> list[str]:
    """Requests are assigned to the analyst who created them. One assigned to someone else (from
    the CLI) is still filtered on when the URL names them, so the drop-down keeps that name."""
    return analysts if not chosen or chosen in analysts else [*analysts, chosen]


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number or 'no'} {noun}s"
