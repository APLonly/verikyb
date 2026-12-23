"""The admin console: users, spend, reports and settings.

Admins only: anyone else gets 403 before a page is drawn, and the API refuses each call anyway.
Creating a user or resetting a password emails a temporary password; when the email cannot go,
the page shows the password this once, so the admin can pass it on in person. That page is never
cached, and the password is never put in a URL, a flash message or a log.
"""

from itertools import chain
from typing import Any

from flask import Blueprint, Response, abort, flash, make_response, redirect, render_template, request, stream_with_context, url_for
from flask.typing import ResponseReturnValue
from flask_login import current_user

from verikyb.accounts.models import Issued
from verikyb.limits import FEW_TOKENS, MAX_RUN_CALLS, MAX_RUN_TOKENS, MIN_RUN_CALLS, MIN_RUN_TOKENS
from verikyb.llm.health import ModelCheck
from verikyb.models import Persona
from verikyb.web.api_client import ApiRejectedError, at_once
from verikyb.web.users import require_sign_in, user_api

bp = Blueprint("admin", __name__, url_prefix="/admin")
PAGE = 5  # users on a page, as many as every other table shows at a time
ROLES = list(Persona)
FIELDS = ("username", "email", "full_name", "role")  # a new user's form
PERIODS = (7, 30, 90)  # days the spend page offers
REPORT_PERIODS = (7, 30, 90, 365)  # days the reports offer
BOUNDS = {"run_tokens": (MIN_RUN_TOKENS, MAX_RUN_TOKENS), "run_llm_calls": (MIN_RUN_CALLS, MAX_RUN_CALLS)}


@bp.before_request
def _admins_only() -> ResponseReturnValue | None:
    if (refused := require_sign_in()) is not None:
        return refused
    if current_user.persona != Persona.ADMIN:
        abort(403)
    return None


@bp.get("/")
def index() -> ResponseReturnValue:
    return redirect(url_for(".users"))


@bp.get("/users")
def users() -> ResponseReturnValue:
    """Every account, a page at a time; the filters stay in the URL. Past the last page (its users
    were deleted, or the URL is an old one) it goes to the last."""
    q = request.args.get("q", "").strip()
    role = request.args.get("role", "")
    status = request.args.get("status", "")
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    chosen = Persona(role) if role in Persona else None
    active = {"active": True, "inactive": False}.get(status)
    found = user_api().accounts(q=q or None, role=chosen, active=active, offset=(page - 1) * PAGE, limit=PAGE)
    pages = max((found.total + PAGE - 1) // PAGE, 1)
    filters: dict[str, Any] = {"q": q, "role": role if chosen else "", "status": status if active is not None else ""}
    if page > pages:
        return redirect(url_for(".users", page=pages, **filters))
    return render_template("admin/users.html", found=found, filters=filters, page=page, pages=pages, page_size=PAGE, roles=ROLES)


@bp.get("/users/new")
def new_user() -> str:
    return render_template("admin/new_user.html", form=dict.fromkeys(FIELDS, ""), error=None, roles=ROLES)


@bp.post("/users")
def create_user() -> ResponseReturnValue:
    form = {name: request.form.get(name, "").strip() for name in FIELDS}
    try:
        issued = user_api().create_account(**form)
    except ApiRejectedError as error:
        return render_template("admin/new_user.html", form=form, error=error.reason, roles=ROLES), error.status_code
    return _issued(issued, new=True)


@bp.get("/users/<username>")
def user(username: str) -> str:
    api = user_api()
    return render_template("admin/user.html", account=api.admin_account(username), events=api.account_events(username), roles=ROLES, error=None)


@bp.post("/users/<username>")
def change_user(username: str) -> ResponseReturnValue:
    change = {name: request.form.get(name, "").strip() for name in ("full_name", "email", "role")}
    return _act(username, lambda api: api.change_account(username, **change), "Saved.")


@bp.post("/users/<username>/active")
def set_active(username: str) -> ResponseReturnValue:
    active = request.form.get("active") == "yes"
    return _act(username, lambda api: api.change_account(username, active=active), "Activated: the user can sign in." if active else "Deactivated: the user is signed out and cannot sign in.")


@bp.post("/users/<username>/reset-password")
def reset_password(username: str) -> ResponseReturnValue:
    try:
        issued = user_api().reset_password(username)
    except ApiRejectedError as error:
        flash(f"Not done: {error.reason}", "danger")
        return redirect(url_for(".user", username=username))
    return _issued(issued, new=False)


@bp.post("/users/<username>/delete")
def delete_user(username: str) -> ResponseReturnValue:
    """Needs the username typed again: deleting cannot be undone from the console."""
    if request.form.get("confirm", "").strip().lower() != username.lower():
        flash("Not deleted: type the username to confirm.", "danger")
        return redirect(url_for(".user", username=username))
    try:
        user_api().delete_account(username)
    except ApiRejectedError as error:
        flash(f"Not deleted: {error.reason}", "danger")
        return redirect(url_for(".user", username=username))
    flash(f"{username} was deleted. The name stays reserved, as the audit trail uses it.", "success")
    return redirect(url_for(".users"))


# What the models cost


@bp.get("/spend")
def spend() -> str:
    return _spend()


@bp.post("/models/check")
def check_models() -> str:
    """Asks each model something trivial now, and shows who answered: for an admin who has just fixed
    the key."""
    return _spend(user_api().check_models())


def _spend(checks: list[ModelCheck] | None = None) -> str:
    days = request.args.get("days", 30, type=int) or 30
    days = days if days in PERIODS else 30
    api = user_api()
    report, models = at_once(lambda: api.spend(days), api.model_status)
    chart = {"currency": "USD", "labels": [row.key for row in report.by_day], "datasets": [{"label": "Cost (USD)", "data": [round(row.cost_usd, 6) for row in report.by_day]}]}
    return render_template("admin/spend.html", report=report, models=models, checks=checks, chart=chart, periods=PERIODS, error=None, form={"model": request.args.get("model", ""), "input": "", "output": "", "effective_from": ""})


@bp.post("/prices")
def set_price() -> ResponseReturnValue:
    """A model's price per million tokens, from a day on (today when the day is left empty)."""
    form = {name: request.form.get(name, "").strip() for name in ("model", "input", "output", "effective_from")}
    try:
        user_api().set_price(form["model"], float(form["input"]), float(form["output"]), form["effective_from"] or None)
    except ValueError:
        flash("Not saved: give both prices as numbers, in US dollars per million tokens.", "danger")
    except ApiRejectedError as error:
        flash(f"Not saved: {error.reason}", "danger")
    else:
        flash(f"Price saved for {form['model']}.", "success")
    return redirect(url_for(".spend"))


# The overall reports


@bp.get("/reports")
def reports() -> str:
    days = _report_days()
    overview = user_api().overview(days)
    chart = {"unit": "requests", "labels": [row.week for row in overview.by_week], "datasets": [{"label": "Created", "data": [row.created for row in overview.by_week]}, {"label": "Decided", "data": [row.submitted for row in overview.by_week]}]}
    return render_template("admin/reports.html", overview=overview, chart=chart, periods=REPORT_PERIODS)


@bp.get("/reports/requests.csv")
def export_requests() -> ResponseReturnValue:
    days = _report_days()
    response = make_response(user_api().requests_csv(days))
    response.headers.update({"Content-Type": "text/csv; charset=utf-8", "Content-Disposition": f'attachment; filename="verikyb-requests-{days}d.csv"', "Cache-Control": "no-store"})
    return response


@bp.get("/reports/chat.jsonl")
def export_chat() -> ResponseReturnValue:
    """Streamed through from the API. The first piece is read before answering, so a refusal or an
    API that cannot be reached gets the usual error page, not a download that breaks off."""
    days = _report_days()
    pieces = user_api().chat_export(days)
    first = next(pieces, b"")
    headers = {"Content-Disposition": f'attachment; filename="verikyb-chat-{days}d.jsonl"', "Cache-Control": "no-store"}
    return Response(stream_with_context(chain([first], pieces)), mimetype="application/x-ndjson", headers=headers)


def _report_days() -> int:
    days = request.args.get("days", 30, type=int) or 30
    return days if days in REPORT_PERIODS else 30


# How much one run may use


@bp.get("/settings")
def settings() -> str:
    return render_template("admin/settings.html", limits=user_api().run_limits(), few_tokens=FEW_TOKENS, bounds=BOUNDS)


@bp.post("/settings")
def set_settings() -> ResponseReturnValue:
    """The run limits, from the next run on. A number the API refuses comes back with its reason."""
    try:
        tokens, calls = int(request.form.get("run_tokens", "").replace(",", "").strip()), int(request.form.get("run_llm_calls", "").strip())
    except ValueError:
        flash("Not saved: give both limits as whole numbers.", "danger")
        return redirect(url_for(".settings"))
    try:
        user_api().set_run_limits(tokens, calls)
    except ApiRejectedError as error:
        flash(f"Not saved: {error.reason}", "danger")
    else:
        flash("Saved. The new limits apply from the next run; runs already going keep theirs.", "success")
    return redirect(url_for(".settings"))


def _act(username: str, action: Any, done: str) -> ResponseReturnValue:
    try:
        action(user_api())
    except ApiRejectedError as error:
        flash(f"Not done: {error.reason}", "danger")
    else:
        flash(done, "success")
    return redirect(url_for(".user", username=username))


def _issued(issued: Issued, *, new: bool) -> ResponseReturnValue:
    """The outcome of a new account or a reset, with the temporary password only if no email took it."""
    response = make_response(render_template("admin/issued.html", issued=issued, new=new))
    response.headers["Cache-Control"] = "no-store"  # the page may hold a password
    return response
