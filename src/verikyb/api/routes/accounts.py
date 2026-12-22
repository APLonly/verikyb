"""Signing in, changing one's password, and the admin's management of accounts.

The sign-in routes take no acting user (nobody is signed in yet); like every route, they are behind
the UI's token. The admin routes need an admin. Each route is a plain function, which FastAPI runs
in its thread pool: a password check takes tens of milliseconds by design, and must not hold up
every other request while it runs.
"""

import asyncio
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse

from verikyb.accounts.mailer import EmailNotSentError, Mailer, password_email
from verikyb.accounts.models import Account, AccountChange, AccountList, Issued, NewAccount, PasswordChange, SignIn
from verikyb.accounts.store import AccountError, AccountNotFoundError, AccountStore, IssuedPassword, SignInRefusedError
from verikyb.agents.runner import Pipeline
from verikyb.api.dependencies import AccountsDep, Admin, Anyone, MailerDep, PipelineDep, ReportsDep, SettingsDep, SpendDep
from verikyb.api.schemas import ErrorResponse
from verikyb.limits import RunLimits, RunLimitStore, RunLimitsView
from verikyb.llm.gateway import LLMGateway
from verikyb.llm.health import ModelCheck, ModelStatus
from verikyb.models import Persona
from verikyb.observability.spend import NewPrice, Price, SpendReport
from verikyb.overview import Overview
from verikyb.settings import Settings

router = APIRouter(tags=["accounts"])  # signing in: nobody is acting yet
directory = APIRouter(
    tags=["accounts"],
    responses={
        401: {"model": ErrorResponse, "description": "No valid API token (when one is set), or no active account acting"},
        403: {"model": ErrorResponse, "description": "The persona may not do this"},
    },
)
admin = APIRouter(
    tags=["admin"],
    responses={
        401: {"model": ErrorResponse, "description": "No valid API token (when one is set), or no active account acting"},
        403: {"model": ErrorResponse, "description": "Only an admin may do this"},
    },
)
REFUSED: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse, "description": "The username or password is wrong, or the account may not sign in"}}
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse, "description": "No such account"}}
BROKEN_RULE: dict[int | str, dict[str, Any]] = {422: {"model": ErrorResponse, "description": "The change breaks an account rule (the message says which)"}}


# Signing in


@router.post("/auth/sign-in", response_model=Account, responses=REFUSED, summary="Check a username and password")
def sign_in(form: SignIn, accounts: AccountsDep) -> Account:
    try:
        return accounts.sign_in(form.username, form.password)
    except SignInRefusedError as error:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(error)) from error


@router.post("/auth/password", response_model=Account, responses=REFUSED | BROKEN_RULE, summary="Change one's own password")
def change_password(form: PasswordChange, accounts: AccountsDep) -> Account:
    try:
        return accounts.change_password(form.username, form.current_password, form.new_password)
    except SignInRefusedError as error:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(error)) from error
    except AccountError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from error


@router.get("/auth/accounts/{username}", response_model=Account, responses=NOT_FOUND, summary="An account, as a session check reads it")
def account(username: str, accounts: AccountsDep) -> Account:
    """What the UI asks on every page: a session whose account is gone, deactivated, or at another
    `auth_version` ends."""
    found = accounts.find(username)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no account named {username}")
    return found


@router.get("/auth/demo-accounts", response_model=list[Account], summary="The demo accounts, in demo mode only")
def demo_accounts(accounts: AccountsDep, settings: SettingsDep) -> list[Account]:
    if not settings.demo:
        return []
    return [account for account in accounts.search(limit=100).accounts if account.is_demo and account.active]


@router.post("/auth/demo-sign-in/{username}", response_model=Account, responses=NOT_FOUND, summary="Sign in as a demo account, in demo mode only")
def demo_sign_in(username: str, accounts: AccountsDep, settings: SettingsDep) -> Account:
    found = accounts.find(username)
    if not settings.demo or found is None or not found.is_demo or not found.active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no demo account named {username}")
    return found


# For everyone signed in


@directory.get("/accounts/analysts", response_model=list[str], summary="The active analysts' usernames, for the assignee filter")
def analysts(_: Anyone, accounts: AccountsDep) -> list[str]:
    return [account.username for account in accounts.search(active=True, limit=500).accounts if account.role in (Persona.ANALYST, Persona.ADMIN)]  # admins create requests too


# The admin console


@admin.get("/admin/accounts", response_model=AccountList, summary="Accounts, filtered and a page at a time")
def list_accounts(
    _: Admin,
    accounts: AccountsDep,
    q: Annotated[str | None, Query(max_length=200, description="Matches the username, name or email")] = None,
    role: Persona | None = None,
    active: bool | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> AccountList:
    return accounts.search(q=q, role=role, active=active, offset=offset, limit=limit)


@admin.post("/admin/accounts", response_model=Issued, status_code=status.HTTP_201_CREATED, responses=BROKEN_RULE, summary="Create an account and email its temporary password")
def create_account(actor: Admin, new: NewAccount, accounts: AccountsDep, mailer: MailerDep, settings: SettingsDep) -> Issued:
    try:
        issued = accounts.create(new, by=actor.user_id)
    except AccountError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from error
    return _deliver(issued, mailer, settings, new=True)


@admin.get("/admin/accounts/{username}", response_model=Account, responses=NOT_FOUND, summary="One account")
def get_account(_: Admin, username: str, accounts: AccountsDep) -> Account:
    return _found(lambda: accounts.get(username))


@admin.get("/admin/accounts/{username}/events", response_model=list[dict[str, Any]], responses=NOT_FOUND, summary="What was done to an account, oldest first")
def account_events(_: Admin, username: str, accounts: AccountsDep) -> list[dict[str, Any]]:
    _found(lambda: accounts.get(username))
    return accounts.events(username)


@admin.patch("/admin/accounts/{username}", response_model=Account, responses=NOT_FOUND | BROKEN_RULE, summary="Change an account: name, email, role, active")
def change_account(actor: Admin, username: str, change: AccountChange, accounts: AccountsDep) -> Account:
    return _found(lambda: accounts.change(username, change, by=actor.user_id))


@admin.post("/admin/accounts/{username}/reset-password", response_model=Issued, responses=NOT_FOUND, summary="Issue a new temporary password, and email it")
def reset_password(actor: Admin, username: str, accounts: AccountsDep, mailer: MailerDep, settings: SettingsDep) -> Issued:
    issued = _found(lambda: accounts.reset_password(username, by=actor.user_id))
    return _deliver(issued, mailer, settings, new=False)


@admin.delete("/admin/accounts/{username}", status_code=status.HTTP_204_NO_CONTENT, responses=NOT_FOUND | BROKEN_RULE, summary="Delete an account (its name stays taken)")
def delete_account(actor: Admin, username: str, accounts: AccountsDep) -> Response:
    _found(lambda: accounts.delete(username, by=actor.user_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# What the models cost


@admin.get("/admin/spend", response_model=SpendReport, summary="Model spend: today, this month, the period, and by day, model, user, request and purpose")
def spend(_: Admin, ledger: SpendDep, days: Annotated[int, Query(ge=1, le=366)] = 30) -> SpendReport:
    return ledger.report(days)


@admin.get("/admin/prices", response_model=list[Price], summary="The price that counts now for each model")
def prices(_: Admin, ledger: SpendDep) -> list[Price]:
    return ledger.prices()


@admin.post("/admin/prices", response_model=Price, status_code=status.HTTP_201_CREATED, responses=BROKEN_RULE, summary="Set a model's price, from a day on (today unless given)")
def set_price(actor: Admin, price: NewPrice, ledger: SpendDep) -> Price:
    try:
        return ledger.set_price(price, by=actor.user_id)
    except ValueError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from error


# Whether the language models answer


@admin.get("/admin/models", response_model=ModelStatus, summary="Whether the language models answer, by the last call made")
def model_status(_: Admin, pipeline: PipelineDep) -> ModelStatus:
    llm = pipeline.deps.llm
    return llm.health.status if isinstance(llm, LLMGateway) else ModelStatus(working=None)


@admin.post("/admin/models/check", response_model=list[ModelCheck], summary="Ask every task's model something trivial, now")
async def check_models(_: Admin, pipeline: PipelineDep) -> list[ModelCheck]:
    """For an admin who has fixed a key: the models that were left alone after failing are tried
    again at once. Each answer costs a few tokens. Empty when the API was started with no gateway."""
    llm = pipeline.deps.llm
    return await llm.check() if isinstance(llm, LLMGateway) else []


# How much one run may use


@admin.get("/admin/run-limits", response_model=RunLimitsView, summary="The run limits now, their defaults, and who changed them")
def run_limits(_: Admin, pipeline: PipelineDep) -> RunLimitsView:
    return _limits(pipeline).view()


@admin.put("/admin/run-limits", response_model=RunLimitsView, responses=BROKEN_RULE, summary="Set the run limits: from the next run on")
def set_run_limits(actor: Admin, limits: RunLimits, pipeline: PipelineDep) -> RunLimitsView:
    return _limits(pipeline).set(limits, by=actor.user_id)


# The overall reports, and what admins export


@admin.get("/admin/overview", response_model=Overview, summary="Requests by status, decision and risk, by week, by analyst and reviewer, and their spend")
async def overview(_: Admin, pipeline: PipelineDep, reports: ReportsDep, days: Annotated[int, Query(ge=1, le=366)] = 30) -> Overview:
    await pipeline.summarise_missing()  # requests made before the reports, once
    return await asyncio.to_thread(reports.report, days)


@admin.get("/admin/exports/requests.csv", summary="Every request created in the period, one row each, as CSV", response_class=Response, responses={200: {"content": {"text/csv": {}}}})
async def export_requests(actor: Admin, pipeline: PipelineDep, reports: ReportsDep, days: Annotated[int, Query(ge=1, le=366)] = 30) -> Response:
    await pipeline.summarise_missing()
    body = await asyncio.to_thread(reports.requests_csv, days, by=actor.user_id)
    return Response(body, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="verikyb-requests-{days}d.csv"', "Cache-Control": "no-store"})


@admin.get("/admin/exports/chat.jsonl", summary="Every chat question in the period with its answer, as JSON Lines", response_class=StreamingResponse, responses={200: {"content": {"application/x-ndjson": {}}}})
def export_chat(actor: Admin, reports: ReportsDep, days: Annotated[int, Query(ge=1, le=366)] = 30) -> StreamingResponse:
    lines = reports.chat_jsonl(days, by=actor.user_id)
    return StreamingResponse(lines, media_type="application/x-ndjson; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="verikyb-chat-{days}d.jsonl"', "Cache-Control": "no-store"})


def _limits(pipeline: Pipeline) -> RunLimitStore:
    if pipeline.limits is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "this API was started without run limits")
    return pipeline.limits


def _found[T](action: Callable[[], T]) -> T:
    """Runs an account action: 404 for no such account, 422 for a broken rule."""
    try:
        result: T = action()
    except AccountNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    except AccountError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from error
    return result


def _deliver(issued: IssuedPassword, mailer: Mailer, settings: Settings, *, new: bool) -> Issued:
    """Emails the temporary password. If the email cannot go, the admin gets the password instead,
    this once, to pass on in person; it is never stored anywhere but as its hash."""
    url = f"{str(settings.public_url).rstrip('/')}/login" if settings.public_url else None
    subject, body = password_email(issued.account, issued.temporary_password, sign_in_url=url, new=new)
    try:
        mailer.send(issued.account.email, subject, body)
    except EmailNotSentError as error:
        return Issued(account=issued.account, emailed=False, email_error=str(error), temporary_password=issued.temporary_password)
    return Issued(account=issued.account, emailed=True)


__all__ = ["AccountStore", "admin", "directory", "router"]
