"""The admin console's user pages, on the real API: listing and filtering, creating a user (the
temporary password shown only when no email took it), changing, deactivating, resetting and
deleting, each with the API's refusal shown when a rule says no. Only an admin gets in."""

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from html import unescape

import pytest
from flask.testing import FlaskClient
from sqlalchemy import Engine, text

from verikyb.accounts.models import NewAccount
from verikyb.accounts.store import AccountStore
from verikyb.llm.health import ModelCheck, ModelStatus
from verikyb.models import Persona, Tab, Workspace
from verikyb.observability.spend import SPEND, Call, NewPrice, SpendContext, SpendLedger
from verikyb.web.api_client import ApiClient
from verikyb.web.app import STATIC
from verikyb.web.blueprints.admin import PAGE

from .conftest import TOKEN, csrf_token, finished, sign_in

NEW = {"full_name": "Asha Rao", "email": "asha@example.com", "username": "asha", "role": "analyst"}


def _post(web: FlaskClient, path: str, **form: str) -> object:
    return web.post(path, data=form | {"csrf_token": csrf_token(web)})


def _create(web: FlaskClient, **changes: str) -> str:
    created = web.post("/admin/users", data=NEW | changes | {"csrf_token": csrf_token(web)})
    assert created.status_code == 200, created.text
    return created.text


@pytest.fixture
def admin(web: FlaskClient) -> FlaskClient:
    return sign_in(web, "admin-1")


@pytest.mark.parametrize("user", ["analyst-1", "reviewer-1"])
@pytest.mark.parametrize("path", ["/admin/users", "/admin/users/new", "/admin/users/analyst-2"])
def test_only_an_admin_opens_the_console(web: FlaskClient, user: str, path: str) -> None:
    page = sign_in(web, user).get(path)

    assert page.status_code == 403
    assert "Your role does not open this page." in page.text


def test_a_visitor_is_sent_to_sign_in_first(web: FlaskClient) -> None:
    assert web.get("/admin/users").location == "/login?next=%2Fadmin%2Fusers"


def test_the_list_shows_every_user_and_filters_in_the_url(admin: FlaskClient) -> None:
    everyone = admin.get("/admin/users").text
    reviewers = admin.get("/admin/users?role=reviewer").text

    assert "<caption>5 users, by username.</caption>" in everyone
    assert all(f">{name}</a>" in everyone for name in ("analyst-1", "analyst-2", "reviewer-1", "reviewer-2", "admin-1"))
    assert 'aria-label="Pages"' not in everyone  # one page, so nothing to turn
    assert "<caption>2 users matching the filters, by username.</caption>" in reviewers
    assert '<option value="reviewer" selected>' in reviewers
    assert ">analyst-1</a>" not in reviewers


def _pager(page: str) -> tuple[str, dict[str, str | None]]:
    """Where the list stands, and the address behind each button; None for one that is off."""
    pager = page.split('<nav class="pager" aria-label="Pages">')[1].split("</nav>")[0]
    links = {name: unescape(url) for url, name in re.findall(r'<a class="[^"]*" href="([^"]+)">(\w+)</a>', pager)}
    return re.findall(r"<span>([^<]+)</span>", pager)[0], {name: links.get(name) for name in ("Previous", "Next")}


def test_the_users_come_five_at_a_time_and_next_and_previous_keep_the_filters(admin: FlaskClient, db_engine: Engine) -> None:
    for n in range(1, 7):
        AccountStore(db_engine).create(NewAccount(username=f"person-{n}", email=f"person-{n}@example.com", full_name=f"Person {n}", role=Persona.ANALYST), by="admin-1")

    where, turn = _pager(admin.get("/admin/users").text)
    assert (where, turn["Previous"]) == ("1\u20135 of 11", None)
    where, turn = _pager(admin.get(turn["Next"] or "").text)
    assert where == "6\u201310 of 11"
    last = admin.get(turn["Next"] or "").text
    assert _pager(last)[0] == "11 of 11"
    assert _pager(last)[1]["Next"] is None
    assert re.findall(r'<a href="/admin/users/([\w-]+)">', last) == ["reviewer-2"]
    assert admin.get("/admin/users?page=9", follow_redirects=True).text == last  # past the end: the last page

    where, turn = _pager(admin.get("/admin/users?role=analyst").text)
    assert where == "1\u20135 of 8"
    where, turn = _pager(admin.get(turn["Next"] or "").text)
    assert where == "6\u20138 of 8"  # still only the analysts


def test_every_table_shows_as_many_rows_at_a_time_as_the_users() -> None:
    """The users come a page at a time from the server; app.js pages every other table."""
    assert f"const ROWS = {PAGE};" in (STATIC / "app.js").read_text(encoding="utf-8")


def test_a_new_user_without_an_email_server_shows_the_temporary_password_once(admin: FlaskClient, api: ApiClient) -> None:
    created = admin.post("/admin/users", data=NEW | {"csrf_token": csrf_token(admin)})

    assert created.headers["Cache-Control"] == "no-store"
    assert "The email could not be sent" in created.text
    password = re.search(r'aria-label="Temporary password">([A-Za-z0-9]{16})<', created.text)
    assert password
    assert password.group(1) not in admin.get("/admin/users/asha").text  # never again
    assert api.sign_in("asha", password.group(1)).must_change_password


def test_the_new_user_form_opens_empty_with_analyst_chosen(admin: FlaskClient) -> None:
    page = admin.get("/admin/users/new")

    assert page.status_code == 200
    assert 'id="username" name="username" value=""' in page.text
    assert 'id="role-analyst" value="analyst" checked' in page.text


def test_a_refused_new_user_comes_back_as_typed_with_the_reason(admin: FlaskClient) -> None:
    _create(admin)

    refused = admin.post("/admin/users", data=NEW | {"email": "other@example.com", "csrf_token": csrf_token(admin)})

    assert refused.status_code == 422
    assert "the username asha is taken" in refused.text
    assert 'value="other@example.com"' in refused.text


def test_an_admin_changes_deactivates_and_reactivates_a_user(admin: FlaskClient, api: ApiClient) -> None:
    _create(admin)

    saved = admin.post("/admin/users/asha", data={"full_name": "Asha R.", "email": "asha@example.com", "role": "reviewer", "csrf_token": csrf_token(admin)}, follow_redirects=True)
    off = admin.post("/admin/users/asha/active", data={"active": "no", "csrf_token": csrf_token(admin)}, follow_redirects=True)
    on = admin.post("/admin/users/asha/active", data={"active": "yes", "csrf_token": csrf_token(admin)}, follow_redirects=True)

    assert "Saved." in saved.text
    assert "Deactivated: the user is signed out and cannot sign in." in off.text
    assert "Activated: the user can sign in." in on.text
    account = api.acting_as("admin-1", "admin").admin_account("asha")  # type: ignore[arg-type]
    assert (account.full_name, account.role, account.active) == ("Asha R.", "reviewer", True)


def test_a_rule_the_api_enforces_is_shown_not_hidden(admin: FlaskClient) -> None:
    refused = admin.post("/admin/users/admin-1/active", data={"active": "no", "csrf_token": csrf_token(admin)}, follow_redirects=True)

    assert "Not done: you cannot deactivate your own account" in refused.text


def test_a_reset_shows_the_new_temporary_password_when_no_email_takes_it(admin: FlaskClient) -> None:
    _create(admin)

    reset = admin.post("/admin/users/asha/reset-password", data={"csrf_token": csrf_token(admin)})

    assert reset.status_code == 200
    assert "Password reset" in reset.text
    assert re.search(r'aria-label="Temporary password">[A-Za-z0-9]{16}<', reset.text)


def test_deleting_needs_the_username_typed_again(admin: FlaskClient) -> None:
    _create(admin)

    kept = admin.post("/admin/users/asha/delete", data={"confirm": "ash", "csrf_token": csrf_token(admin)}, follow_redirects=True)
    deleted = admin.post("/admin/users/asha/delete", data={"confirm": "ASHA", "csrf_token": csrf_token(admin)}, follow_redirects=True)

    assert "Not deleted: type the username to confirm." in kept.text
    assert "asha was deleted." in deleted.text
    assert ">asha</a>" not in admin.get("/admin/users").text


def test_the_users_page_shows_what_was_done_to_the_account(admin: FlaskClient) -> None:
    _create(admin)
    admin.post("/admin/users/asha/active", data={"active": "no", "csrf_token": csrf_token(admin)})

    page = admin.get("/admin/users/asha").text

    assert "Account created" in page
    assert "Account changed" in page
    assert "Active: False" in page


@pytest.fixture
def far_east(db_engine: Engine) -> Iterator[None]:
    """A database 14 hours ahead: Postgres gives its times in its server's own time zone, which on a
    developer's machine is seldom UTC."""
    change = f'ALTER DATABASE "{db_engine.url.database}" '
    with db_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(change + "SET timezone TO 'Pacific/Kiritimati'"))
        yield
        connection.execute(text(change + "RESET timezone"))


@pytest.mark.usefixtures("far_east")  # before `admin`, whose API then connects to it
def test_the_console_s_times_are_in_utc_as_it_says_wherever_the_database_is(admin: FlaskClient, db_engine: Engine) -> None:
    _unanswered(db_engine)
    admin.post("/admin/settings", data={"run_tokens": "120,000", "run_llm_calls": "40", "csrf_token": csrf_token(admin)})
    _create(admin)
    with db_engine.begin() as connection:
        connection.execute(text("UPDATE users SET last_login_at = now() WHERE username = 'admin-1'"))  # a demo user's sign-in is not noted

    shown = {path: re.findall(r"\b\d\d [A-Z][a-z]{2} (?:\d{4}|at)(?: \d\d:\d\d)?", admin.get(path).text) for path in ("/admin/spend", "/admin/settings", "/admin/users", "/admin/users/asha")}

    just_now = {(datetime.now(UTC) - timedelta(minutes=n)).strftime(form) for n in range(3) for form in ("%d %b %Y %H:%M", "%d %b at %H:%M", "%d %b %Y")}
    assert all(shown.values()), shown  # the last failure, the change of a limit, the last sign-in
    assert [":" in moment for moment in shown["/admin/users/asha"]] == [False, True]  # the day it was created, and when, in its history
    assert {moment for moments in shown.values() for moment in moments} <= just_now


def test_every_admin_form_carries_a_csrf_token(admin: FlaskClient) -> None:
    _create(admin)
    pages = [admin.get(path).text for path in ("/admin/users", "/admin/users/new", "/admin/users/asha", "/admin/spend", "/admin/settings")]

    forms = [form for page in pages for form in re.findall(r"<form\b.*?</form>", page, re.DOTALL) if 'method="post"' in form]

    assert len(forms) >= 8
    assert all(TOKEN.search(form) for form in forms)


# What the models cost


def _spent(db_engine: Engine, user: str = "analyst-1", tokens: tuple[int | None, int | None] = (2_000_000, 1_000_000)) -> None:
    token = SPEND.set(SpendContext(user, "pipeline", "KYB-01"))
    try:
        SpendLedger(db_engine).record(Call("extraction", "openai/gpt-oss-20b", tokens[0], tokens[1], None, streamed=False, seconds=1.0))
    finally:
        SPEND.reset(token)


def test_the_spend_page_shows_tokens_and_says_which_models_need_a_price(admin: FlaskClient, db_engine: Engine) -> None:
    _spent(db_engine)

    page = admin.get("/admin/spend").text

    assert "1 model call, 3,000,000 tokens" in page
    assert "+ 1 unpriced" in page
    assert "These models were called but have no price" in page
    assert "openai/gpt-oss-20b" in page
    assert "The models called in this period have no price yet, so there is no cost to draw." in page  # not "nothing was spent"
    assert "Nothing was spent" not in page
    assert 'data-kind="spend"' not in page


def test_a_price_set_on_the_page_prices_the_calls_made_since_its_day(admin: FlaskClient, db_engine: Engine) -> None:
    _spent(db_engine)

    saved = admin.post("/admin/prices", data={"model": "openai/gpt-oss-20b", "input": "0.10", "output": "0.50", "effective_from": "2026-01-01", "csrf_token": csrf_token(admin)}, follow_redirects=True)

    assert "Price saved for openai/gpt-oss-20b." in saved.text
    assert "$0.70" in saved.text  # 2M in at $0.10, 1M out at $0.50
    assert 'data-kind="spend"' in saved.text  # and drawn
    assert "These models were called but have no price" not in saved.text


def test_prices_saved_without_a_day_price_the_calls_already_made(admin: FlaskClient, db_engine: Engine) -> None:
    _spent(db_engine, tokens=(60, 7))  # a test of the connection: far less than a cent
    for model in ("deepseek-ai/DeepSeek-V3", "deepseek-ai/deepseek-v3"):
        SpendLedger(db_engine).record(Call("reasoning", model, 1_000_000, 0, None, streamed=False, seconds=1.0))

    for model, price in (("openai/gpt-oss-20b", "0.07"), ("deepseek-ai/DeepSeek-V3", "0.32")):
        page = admin.post("/admin/prices", data={"model": model, "input": price, "output": "0.30", "effective_from": "", "csrf_token": csrf_token(admin)}, follow_redirects=True).text

    assert "no price" not in page
    assert "unpriced" not in page
    assert "$0.64" in page  # both calls, under either name
    assert "&lt;$0.0001" in page  # the test of the connection: never shown as nothing
    assert "$0.0000" not in page


def test_a_day_that_cost_a_small_part_of_a_cent_is_still_drawn(admin: FlaskClient, db_engine: Engine) -> None:
    _spent(db_engine, tokens=(60, 7))
    SpendLedger(db_engine).set_price(NewPrice(model="openai/gpt-oss-20b", input_usd_per_million=0.07, output_usd_per_million=0.30), by="admin-1")

    [chart] = re.findall(r"data-chart='([^']+)'", admin.get("/admin/spend").text)

    assert json.loads(chart)["datasets"][0]["data"][-1] == pytest.approx(0.000006)


@pytest.mark.parametrize(("form", "message"), [({"input": "cheap", "output": "1"}, "give both prices as numbers"), ({"input": "-1", "output": "1"}, "a price cannot be negative")])
def test_a_price_that_cannot_be_saved_says_why(admin: FlaskClient, form: dict[str, str], message: str) -> None:
    refused = admin.post("/admin/prices", data={"model": "m", "effective_from": "", **form, "csrf_token": csrf_token(admin)}, follow_redirects=True)

    assert f"Not saved: {message}" in refused.text


@pytest.mark.parametrize("days", ["7", "90", "12345"])
def test_the_period_is_one_of_those_offered(admin: FlaskClient, days: str) -> None:
    page = admin.get(f"/admin/spend?days={days}").text

    shown = days if days in ("7", "90") else "30"
    assert f'<option value="{shown}" selected>' in page


def test_only_an_admin_sees_the_spend(web: FlaskClient) -> None:
    assert sign_in(web, "reviewer-1").get("/admin/spend").status_code == 403


# Whether the models answer: when none does nothing is spent, and the spend page must say why

SUSPENDED = "the model provider refused the API key (API key is suspended)"


def _models_panel(page: str) -> str:
    """The page's panel about the language models, as text."""
    panel = re.search(r'<section class="panel" aria-labelledby="models-title">.*?</section>', page, re.DOTALL)
    assert panel, "the page has no panel about the models"
    return " ".join(re.sub(r"<[^>]+>", " ", panel.group(0)).split())


def _unanswered(db_engine: Engine, why: str = SUSPENDED) -> None:
    SpendLedger(db_engine).record(Call("extraction", "", None, None, None, streamed=False, seconds=1.0, error=why))


def test_before_any_call_the_models_are_not_used_yet(admin: FlaskClient) -> None:
    panel = _models_panel(admin.get("/admin/spend").text)

    assert panel.startswith("Language models Not used yet No model has been called since the service started.")
    assert "unanswered" not in panel


def test_when_no_model_answers_the_spend_page_says_why_nothing_was_spent(admin: FlaskClient, db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ApiClient, "model_status", lambda _: ModelStatus(working=False, problem=SUSPENDED, at=datetime.now(UTC)))
    _unanswered(db_engine)

    panel = _models_panel(admin.get("/admin/spend").text)

    assert "Not answering The model provider refused the API key (API key is suspended). A call nobody answers costs nothing" in panel
    assert "Check the key and the account with the model provider" in panel
    assert "1 call went unanswered in the last 30 days" in panel


def test_after_a_restart_the_last_call_on_record_says_whether_the_models_answer(admin: FlaskClient, db_engine: Engine) -> None:
    _unanswered(db_engine)
    failing = _models_panel(admin.get("/admin/spend").text)
    _spent(db_engine)  # answered since: that trouble is over
    over = _models_panel(admin.get("/admin/spend").text)

    assert "Not answering The model provider refused the API key" in failing
    assert "Not answering" not in over
    assert "1 call went unanswered in the last 30 days" in over  # it did happen


def test_models_that_answer_are_said_to_work(admin: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ApiClient, "model_status", lambda _: ModelStatus(working=True, at=datetime(2026, 12, 22, 10, 30, tzinfo=UTC)))

    assert _models_panel(admin.get("/admin/spend").text).startswith("Language models Working The last call was answered, 22 Dec 10:30 UTC.")


def test_testing_the_connection_says_for_each_use_which_model_answered(admin: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    checks = [ModelCheck(task="extraction", model="openai/gpt-oss-20b", seconds=0.8), ModelCheck(task="vision", seconds=1.2, problem=SUSPENDED)]
    monkeypatch.setattr(ApiClient, "check_models", lambda _: checks)

    tested = admin.post("/admin/models/check", data={"csrf_token": csrf_token(admin)})

    assert tested.status_code == 200
    panel = _models_panel(tested.text)
    assert "Extraction Answered openai/gpt-oss-20b 0.8" in panel
    assert f"Vision No answer {SUSPENDED} 1.2" in panel


def test_with_no_models_the_test_says_there_is_nothing_to_test(admin: FlaskClient) -> None:
    tested = admin.post("/admin/models/check", data={"csrf_token": csrf_token(admin)})  # the API here was opened without any

    assert "The service was started without its language models, so there is nothing to test." in _models_panel(tested.text)


def test_only_an_admin_tests_the_connection(web: FlaskClient) -> None:
    reviewer = sign_in(web, "reviewer-1")

    assert reviewer.post("/admin/models/check", data={"csrf_token": csrf_token(reviewer)}).status_code == 403


# How much one run may use


def test_the_settings_page_shows_the_limits_and_their_defaults(admin: FlaskClient) -> None:
    page = admin.get("/admin/settings").text

    assert 'id="run_tokens" name="run_tokens"' in page
    assert "No change yet: the defaults from config/thresholds.yaml apply." in page


def test_saving_the_limits_applies_them_and_lists_the_change(admin: FlaskClient) -> None:
    saved = admin.post("/admin/settings", data={"run_tokens": "120,000", "run_llm_calls": "40", "csrf_token": csrf_token(admin)}, follow_redirects=True)

    assert "Saved. The new limits apply from the next run" in saved.text
    assert 'value="120000"' in saved.text
    assert "admin-1</td><td>Run tokens</td>" in saved.text


@pytest.mark.parametrize(("form", "message"), [({"run_tokens": "lots", "run_llm_calls": "40"}, "give both limits as whole numbers"), ({"run_tokens": "10", "run_llm_calls": "40"}, "run_tokens: ")])
def test_limits_that_cannot_be_saved_say_why(admin: FlaskClient, form: dict[str, str], message: str) -> None:
    refused = admin.post("/admin/settings", data=form | {"csrf_token": csrf_token(admin)}, follow_redirects=True)

    assert f"Not saved: {message}" in refused.text


def test_a_low_token_limit_is_warned_about(admin: FlaskClient) -> None:
    page = admin.post("/admin/settings", data={"run_tokens": "20000", "run_llm_calls": "40", "csrf_token": csrf_token(admin)}, follow_redirects=True).text

    assert "most runs will reach it before the" in page


def test_only_an_admin_sees_the_settings(web: FlaskClient) -> None:
    assert sign_in(web, "analyst-1").get("/admin/settings").status_code == 403


# The overall reports


def test_the_reports_page_counts_the_requests_and_offers_both_exports(admin: FlaskClient, api: ApiClient) -> None:
    api.acting_as("analyst-1", Persona.ANALYST).create_request("Calder & Finch Payments Ltd", "GB", "99000105")

    page = admin.get("/admin/reports?days=7").text

    assert '<option value="7" selected>' in page
    assert 'data-kind="counts"' in page
    assert 'href="/admin/reports/requests.csv?days=7"' in page
    assert 'href="/admin/reports/chat.jsonl?days=7"' in page
    assert '<td>analyst-1</td><td class="text-end">1</td>' in page


def test_the_requests_csv_downloads_through_the_ui(admin: FlaskClient, api: ApiClient) -> None:
    api.acting_as("analyst-1", Persona.ANALYST).create_request("Calder & Finch Payments Ltd", "GB", "99000105")

    download = admin.get("/admin/reports/requests.csv?days=30")

    assert download.status_code == 200
    assert download.headers["Content-Disposition"] == 'attachment; filename="verikyb-requests-30d.csv"'
    assert download.data.decode().splitlines()[1].startswith("KYB-01,")


def test_the_chat_export_streams_through_the_ui(admin: FlaskClient, api: ApiClient) -> None:
    analyst = api.acting_as("analyst-1", Persona.ANALYST)
    analyst.create_request("Calder & Finch Payments Ltd", "GB", "99000105")
    finished(analyst, "KYB-01")
    analyst.ask("KYB-01", Workspace.CUSTOMER, Tab.PROFILE, "Who are the directors?")

    download = admin.get("/admin/reports/chat.jsonl?days=30")

    assert download.headers["Content-Disposition"] == 'attachment; filename="verikyb-chat-30d.jsonl"'
    [line] = download.data.decode().splitlines()
    assert json.loads(line)["question"] == "Who are the directors?"


def test_only_an_admin_opens_the_reports_or_their_exports(web: FlaskClient) -> None:
    sign_in(web, "reviewer-1")

    assert {web.get(path).status_code for path in ("/admin/reports", "/admin/reports/requests.csv", "/admin/reports/chat.jsonl")} == {403}
