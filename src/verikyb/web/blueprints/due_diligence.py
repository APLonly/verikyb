"""The due diligence workspace: the request list, the new-request form with its documents, and
each request's tabs, every tab at its own URL.

Every page asks the API, acting as the signed-in user. The API validates every input and enforces
every persona rule; the pages only hide what the user's persona cannot do, and pass on the API's
reason when it refuses.
"""

from enum import StrEnum
from typing import Any, get_args

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue
from werkzeug.datastructures import MultiDict
from werkzeug.routing import BaseConverter

from verikyb.api.schemas import Jurisdiction
from verikyb.models import WORKSPACE_TABS, Persona, RequestStatus, RiskLevel, Tab, Workspace
from verikyb.web.api_client import ApiRejectedError
from verikyb.web.users import DEMO_USERS, require_sign_in, user_api

bp = Blueprint("due_diligence", __name__, url_prefix="/due-diligence")
bp.before_request(require_sign_in)

TABS = WORKSPACE_TABS[Workspace.DUE_DILIGENCE]
MAX_DOCUMENTS = 5  # per request; the API checks each one's type and size
JURISDICTIONS = {"GB": "United Kingdom", "IN": "India"}  # the registries the agents search, as the API's Jurisdiction lists them
FORM_FIELDS = ("customer_name", "company_number", "jurisdiction")
assert tuple(JURISDICTIONS) == get_args(Jurisdiction), "the form offers exactly the jurisdictions the API accepts"


class RequestIdConverter(BaseConverter):
    """Matches request IDs only (KYB-01), so nothing else reaches the API as a path: any other
    URL is a 404 before a view runs."""

    regex = r"KYB-\d{2,}"


@bp.context_processor
def _choices() -> dict[str, Any]:
    """The drop-downs' options come from the models, never typed into the HTML."""
    return {"RequestStatus": RequestStatus, "RiskLevel": RiskLevel, "jurisdictions": JURISDICTIONS}


@bp.get("/")
def index() -> str:
    """The list, newest first. Filters travel in the URL, so a filtered list can be bookmarked
    and shared; the API applies them. A status or risk tier the list does not know is not
    applied, and the page says so rather than showing a list that looks filtered but is not."""
    filters = {name: request.args.get(name, "").strip() for name in ("q", "status", "risk_tier", "assignee")}
    status, risk_tier = _choice(RequestStatus, filters["status"]), _choice(RiskLevel, filters["risk_tier"])
    ignored = [f"{name.replace('_', ' ')} {filters[name]!r}" for name, value in (("status", status), ("risk_tier", risk_tier)) if filters[name] and value is None]
    filters |= {"status": status or "", "risk_tier": risk_tier or ""}
    requests = user_api().requests(status=status, risk_tier=risk_tier, assignee=filters["assignee"] or None, q=filters["q"] or None)
    return render_template("due_diligence/index.html", requests=requests, filters=filters, ignored=ignored, assignees=_assignees(filters["assignee"]))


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
    detail = api.request(request_id)
    context: dict[str, Any]
    if tab == Tab.SUMMARY:
        context = {"audit": api.audit(request_id)}
    elif tab == Tab.QUESTIONNAIRE:
        context = {"questions": api.questionnaire(), "answers": {answer.question_id: answer for answer in detail.case.answers}}
    else:
        context = {"report": api.report(request_id)}
    return render_template("due_diligence/workspace.html", detail=detail, tab=tab, tabs=TABS, **context)


def _new_form(form: MultiDict[str, str], error: str | None = None) -> str:
    return render_template("due_diligence/new.html", form={name: form.get(name, "") for name in FORM_FIELDS}, error=error)


def _choice[E: StrEnum](kind: type[E], value: str) -> E | None:
    """The member a filter names, or None for an empty or unknown one."""
    try:
        return kind(value) if value else None
    except ValueError:
        return None


def _assignees(chosen: str) -> list[str]:
    """Requests are assigned to the analyst who created them. One assigned to someone else (from
    the CLI) is still filtered on when the URL names them, so the drop-down keeps that name."""
    analysts = [user.id for user in DEMO_USERS.values() if user.persona is Persona.ANALYST]
    return analysts if not chosen or chosen in analysts else [*analysts, chosen]


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number or 'no'} {noun}s"
