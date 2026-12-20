"""The `verikyb` command: create a KYB request, let the agents run, and record the review.

verikyb run "Ardent Freight Services Ltd" --jurisdiction GB
verikyb review KYB-01 --decision reject --risk-level high --reviewer reviewer-1
verikyb second-review KYB-01 --reviewer reviewer-2 [--send-back --reason "..."]
verikyb clear-flag KYB-01 FLAG-2 --reviewer reviewer-1 --reason "..."
verikyb confirm-entity KYB-01 --company-number 99000101
verikyb retry KYB-01
verikyb show KYB-01
verikyb db upgrade     # bring the database's tables up to date (production: run on each release)
verikyb db status      # the database's migration, the code's, and its environment
verikyb users create-admin --username asha --email asha@example.com --name "Asha Rao"

A command that cannot be done, an answer the review rules reject, or a run that stopped on an
error exits with status 1.
"""

import argparse
import asyncio
import logging
import sys
import textwrap
from pathlib import Path

from pydantic import ValidationError

from verikyb.accounts.models import NewAccount
from verikyb.accounts.store import AccountError, AccountStore
from verikyb.agents.nodes.entity_resolver import NONE_OF_THESE
from verikyb.agents.runner import InvalidAnswerError, Pipeline, WrongStepError, open_pipeline
from verikyb.case import CaseView, ConfirmEntityPause, HumanReviewPause, SecondReviewPause
from verikyb.config import load_questionnaire, load_thresholds
from verikyb.db import DatabaseNotConfiguredError, WrongEnvironmentError, create_db_engine, prepare_database
from verikyb.db.migrate import current, head, marked_environment, upgrade_database
from verikyb.ingestion.pii import PiiMasker, mask_logs
from verikyb.models import DecisionOutcome, FlagStatus, Persona, RiskLevel
from verikyb.observability.tracing import configure_tracing, reset_tracing
from verikyb.settings import Settings, get_settings
from verikyb.sources.http import SourceUnavailableError

WIDTH = 100
RESUMING = ("review", "second-review", "confirm-entity")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    if args.command == "db":
        return _database(args.action, settings)
    if args.command == "users":
        return _create_admin(args, settings)
    logging.basicConfig(level=logging.WARNING)
    mask_logs(PiiMasker(load_thresholds(settings.config_dir).guardrails.pii_score))
    configure_tracing(settings)
    try:
        outcome = asyncio.run(_dispatch(args, settings))
    finally:
        reset_tracing()  # sends what is pending before the process ends
    if isinstance(outcome, str):
        print(f"error: {outcome}", file=sys.stderr)
        return 1
    print(render(outcome, settings))
    if outcome.failed:
        print(f"error: the run stopped at {outcome.failed.step}: {outcome.failed.error}", file=sys.stderr)
        return 1
    rejected = getattr(outcome.waiting_for, "error", None)
    if args.command in RESUMING and rejected:
        print(f"error: answer rejected: {rejected}", file=sys.stderr)
        return 1
    return 0


async def _dispatch(args: argparse.Namespace, settings: Settings) -> CaseView | str:
    try:
        async with open_pipeline(settings) as pipeline:
            try:
                return await _command(pipeline, args)
            except (LookupError, WrongStepError, InvalidAnswerError) as error:  # caught before the MCP task group wraps it
                return str(error)
            except ValidationError as error:
                return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
    except (FileNotFoundError, SourceUnavailableError) as error:  # demo data missing, found before anything is opened
        return str(error)
    except (DatabaseNotConfiguredError, WrongEnvironmentError) as error:  # before any request is touched
        return str(error)


def _create_admin(args: argparse.Namespace, settings: Settings) -> int:
    """An admin account, from the command line: how production gets its first one, since it starts
    with none. The temporary password is printed here, once, for whoever runs the command."""
    try:
        engine = create_db_engine(settings)
        try:
            prepare_database(engine, settings.environment)
            issued = AccountStore(engine).create(NewAccount(username=args.username, email=args.email, full_name=args.name, role=Persona.ADMIN), by="cli")
        finally:
            engine.dispose()
    except (DatabaseNotConfiguredError, WrongEnvironmentError, AccountError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except ValidationError as error:
        print("error: " + "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()), file=sys.stderr)
        return 1
    expires = issued.account.password_expires_at
    print(f"admin {issued.account.username} created; temporary password (shown once): {issued.temporary_password}")
    print(f"sign in and choose a new password before {expires:%d %B %Y}." if expires else "sign in and choose a new password.")
    return 0


def _database(action: str, settings: Settings) -> int:
    """`db upgrade` applies every pending migration (and marks a new database with this
    environment); `db status` changes nothing."""
    try:
        engine = create_db_engine(settings)
        try:
            if action == "upgrade":
                upgrade_database(engine, settings.environment)
            found, needed, marked = current(engine), head(), marked_environment(engine)
        finally:
            engine.dispose()
    except (DatabaseNotConfiguredError, WrongEnvironmentError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    state = "up to date" if found == needed else f"behind: run `verikyb db upgrade` to reach {needed}"
    print(f"migration {found or 'none'} ({state}); environment {marked or 'not marked yet'}; this is {settings.environment}")
    return 0 if found == needed else 1


async def _command(pipeline: Pipeline, args: argparse.Namespace) -> CaseView:
    if args.command == "run":
        return await pipeline.start(args.name, args.jurisdiction, args.number, args.documents, args.analyst)
    if args.command == "review":
        answer = {"outcome": args.decision, "risk_level": args.risk_level, "decided_by": args.reviewer, "override_reason": args.reason}
        return await pipeline.resume(args.request_id, "human_review", answer)
    if args.command == "second-review":
        second = {"reviewer": args.reviewer} | ({"approve": False, "reason": args.reason} if args.send_back else {})
        return await pipeline.resume(args.request_id, "second_review", second)
    if args.command == "clear-flag":
        return await pipeline.clear_flag(args.request_id, args.flag_id, args.reason, args.reviewer)
    if args.command == "confirm-entity":
        number = None if args.company_number == NONE_OF_THESE else args.company_number
        return await pipeline.confirm_entity(args.request_id, number, args.analyst)
    if args.command == "retry":
        return await pipeline.retry(args.request_id)
    return await pipeline.load(args.request_id)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="verikyb", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="create a KYB request and run the agents")
    run.add_argument("name", help="company name as the customer gave it")
    run.add_argument("--jurisdiction", default="GB", choices=["GB", "IN"])
    run.add_argument("--number", help="registration number, if known")
    run.add_argument("--documents", nargs="*", default=[], type=_existing_file, help="document files to read")
    run.add_argument("--analyst", default="analyst-1")
    review = commands.add_parser("review", help="the reviewer's decision")
    review.add_argument("request_id")
    review.add_argument("--decision", required=True, choices=list(DecisionOutcome))
    review.add_argument("--risk-level", required=True, choices=list(RiskLevel))
    review.add_argument("--reviewer", required=True)
    review.add_argument("--reason", help="required when overriding the suggested risk level")
    second = commands.add_parser("second-review", help="second reviewer for a high-risk approval")
    second.add_argument("request_id")
    second.add_argument("--reviewer", required=True)
    second.add_argument("--send-back", action="store_true", help="do not approve: send the decision back to the first review")
    second.add_argument("--reason", help="required with --send-back")
    clear = commands.add_parser("clear-flag", help="clear a risk flag, with the reason, before deciding")
    clear.add_argument("request_id")
    clear.add_argument("flag_id")
    clear.add_argument("--reviewer", required=True)
    clear.add_argument("--reason", required=True)
    confirm = commands.add_parser("confirm-entity", help="pick the registry match for a request")
    confirm.add_argument("request_id")
    confirm.add_argument("--company-number", required=True, help=f"one of the candidates, or '{NONE_OF_THESE}'")
    confirm.add_argument("--analyst", default="analyst-1")
    retry = commands.add_parser("retry", help="run a request that stopped (on an error, or mid-run) again, from where it stopped")
    retry.add_argument("request_id")
    show = commands.add_parser("show", help="print a request")
    show.add_argument("request_id")
    database = commands.add_parser("db", help="the database: bring it up to date, or see where it is")
    database.add_argument("action", choices=["upgrade", "status"])
    users = commands.add_parser("users", help="accounts: create an admin (production starts with none)")
    users.add_argument("action", choices=["create-admin"])
    users.add_argument("--username", required=True)
    users.add_argument("--email", required=True)
    users.add_argument("--name", required=True, help="the full name")
    return parser


def _existing_file(value: str) -> str:
    """A document path, checked now rather than found missing halfway through the run, and kept
    absolute so the run does not depend on the directory it was started from."""
    path = Path(value)
    if not path.is_file():
        raise argparse.ArgumentTypeError(f"no such file: {value}")
    return str(path.resolve())


def render(view: CaseView, settings: Settings) -> str:
    """A readable text report of a case, ending with what it waits for and the command to answer."""
    case, request = view.case, view.case.request
    name = case.registry.name if case.registry else request.customer_name
    out = [f"{request.request_id}  {name}  |  status: {request.status}  |  suggested risk: {(request.risk_tier or 'pending').upper()}"]
    if case.customer and not case.customer.is_synthetic:
        out.append("Real firm: automated signals, not findings.")
    if case.report:
        out += _heading("Summary") + _wrap(case.report.summary)
    if case.flags:
        out += _heading("Risk flags")
        for flag in case.flags:
            cleared = f" [cleared: {flag.cleared_reason}]" if flag.status is FlagStatus.CLEARED else ""
            out += _wrap(f"{flag.flag_id} {flag.severity.upper():6} {flag.category}: {flag.title}{cleared}", hang="       ")
            out.append(f"       policy: {', '.join(flag.policy_citations)}")
    questions = {q.id: q.text for q in load_questionnaire(settings.config_dir).questions}
    if case.answers:
        out += _heading("KYB questionnaire")
        for answer in case.answers:
            out.append(f"- {questions.get(answer.question_id, answer.question_id)}")
            confidence = f", confidence {answer.confidence:.2f}" if answer.confidence is not None else ""
            detail = f"{answer.value}  [{answer.source}{confidence}; cites {', '.join(answer.evidence_ids)}]" if answer.value is not None else "(needs customer input)"
            out += _wrap(detail, indent="    ")
    if case.report:
        draft = "DRAFT " if case.report.is_draft else ""
        out += _heading(f"Due diligence report ({draft}v{case.report.version})")
        for section in case.report.sections:
            out.append(section.title)
            for claim in section.claims:
                out += _wrap(f"- {claim.text} [{', '.join(claim.evidence_ids)}]", hang="  ")
    for title, notes in (("Insights", [i.text for i in case.insights]), ("Critic notes", case.critic_notes), ("Not available", case.unavailable), ("Withheld", case.withheld)):
        if notes:
            out += _heading(title) + [line for note in notes for line in _wrap(f"- {note}", hang="  ")]
    if case.returned_reviews:
        out += _heading("Sent back by the second reviewer") + [line for r in case.returned_reviews for line in _wrap(f"- {r.outcome} at {r.risk_level} risk by {r.first_reviewer}, sent back by {r.returned_by}: {r.reason}", hang="  ")]
    if case.decision:
        decision = case.decision
        second = f", second reviewer {decision.second_reviewer}" if decision.second_reviewer else ""
        reason = f" (override: {decision.override_reason})" if decision.is_override else ""
        out += [*_heading("Decision"), f"{decision.outcome} at {decision.risk_level} risk by {decision.decided_by}{second}{reason}"]
    if view.failed:
        out += _heading("Run stopped") + _wrap(f"{view.failed.step} failed: {view.failed.error}. Once the cause is fixed: verikyb retry {request.request_id}")
    if view.waiting_for:
        out += _heading("Waiting for") + _wrap(_next_step(request.request_id, view.waiting_for))
    return "\n".join(out)


def _next_step(request_id: str, waiting: HumanReviewPause | SecondReviewPause | ConfirmEntityPause) -> str:
    """What the request waits for and the exact command to answer it, with the rejected answer's
    error when there was one."""
    match waiting:
        case ConfirmEntityPause(reason=reason, candidates=candidates):
            listed = "; ".join(f"{c.number} {c.name} ({c.status}, score {c.score})" for c in candidates)
            return f"the analyst to pick the registry match ({reason}): {listed}. verikyb confirm-entity {request_id} --company-number <number|{NONE_OF_THESE}>"
        case SecondReviewPause():
            error = f" Previous answer rejected: {waiting.error}" if waiting.error else ""
            return f'a second reviewer (not {waiting.first_reviewer}) to approve {waiting.outcome} at {waiting.risk_level} risk: verikyb second-review {request_id} --reviewer <id>, or send it back: --send-back --reason "<why>".{error}'
        case HumanReviewPause():
            returned = f" Sent back by {waiting.returned_by}: {waiting.returned_reason}." if waiting.returned_by else ""
            error = f" Previous answer rejected: {waiting.error}" if waiting.error else ""
            return f"human review (suggested {waiting.suggested_risk_level}, {waiting.flags} open flags):{returned} verikyb review {request_id} --decision <{'|'.join(DecisionOutcome)}> --risk-level <{'|'.join(RiskLevel)}> --reviewer <id> [--reason <why>].{error}"


def _heading(title: str) -> list[str]:
    return ["", f"== {title} =="]


def _wrap(text: str, indent: str = "", hang: str = "") -> list[str]:
    return textwrap.wrap(text, WIDTH, initial_indent=indent, subsequent_indent=indent + hang) or [""]


if __name__ == "__main__":
    sys.exit(main())
