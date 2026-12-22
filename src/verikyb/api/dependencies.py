"""What the routes depend on: the objects the app opens at startup, the settings, and who is
acting. A route's first parameter is its access rule: `actor: Analyst` refuses anyone but
analysts, before anything else about the call is looked at."""

from typing import Annotated

from fastapi import Depends, Request

from verikyb.accounts.mailer import Mailer
from verikyb.accounts.store import AccountStore
from verikyb.agents.runner import Pipeline
from verikyb.api.auth import Actor, acting_as
from verikyb.api.worker import Worker
from verikyb.chat.assistant import ChatAssistant
from verikyb.models import Persona
from verikyb.observability.spend import SpendLedger
from verikyb.overview import OverviewReports
from verikyb.settings import Settings, get_settings


def _pipeline(request: Request) -> Pipeline:
    pipeline: Pipeline = request.app.state.pipeline
    return pipeline


def _worker(request: Request) -> Worker:
    worker: Worker = request.app.state.worker
    return worker


def _assistant(request: Request) -> ChatAssistant:
    assistant: ChatAssistant = request.app.state.assistant
    return assistant


def _accounts(request: Request) -> AccountStore:
    accounts: AccountStore = request.app.state.accounts
    return accounts


def _spend(request: Request) -> SpendLedger:
    ledger: SpendLedger = request.app.state.spend
    return ledger


def _reports(request: Request) -> OverviewReports:
    reports: OverviewReports = request.app.state.reports
    return reports


def _mailer(request: Request) -> Mailer:
    mailer: Mailer = request.app.state.mailer
    return mailer


PipelineDep = Annotated[Pipeline, Depends(_pipeline)]
AccountsDep = Annotated[AccountStore, Depends(_accounts)]
MailerDep = Annotated[Mailer, Depends(_mailer)]
SpendDep = Annotated[SpendLedger, Depends(_spend)]
ReportsDep = Annotated[OverviewReports, Depends(_reports)]
WorkerDep = Annotated[Worker, Depends(_worker)]
AssistantDep = Annotated[ChatAssistant, Depends(_assistant)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
Anyone = Annotated[Actor, Depends(acting_as(*Persona))]  # any signed-in persona
# An admin may do an analyst's and a reviewer's work too; a high-risk approval still needs two people.
Analyst = Annotated[Actor, Depends(acting_as(Persona.ANALYST, Persona.ADMIN))]
Reviewer = Annotated[Actor, Depends(acting_as(Persona.REVIEWER, Persona.ADMIN))]
Admin = Annotated[Actor, Depends(acting_as(Persona.ADMIN))]
