"""The admin console's user pages, on the real API: listing and filtering, creating a user (the
temporary password shown only when no email took it), changing, deactivating, resetting and
deleting, each with the API's refusal shown when a rule says no. Only an admin gets in."""

import json
import re

import pytest
from flask.testing import FlaskClient
from sqlalchemy import Engine

from verikyb.models import Persona, Tab, Workspace
from verikyb.observability.spend import SPEND, Call, SpendContext, SpendLedger
from verikyb.web.api_client import ApiClient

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

    assert "<caption>5 users</caption>" in everyone
    assert all(f">{name}</a>" in everyone for name in ("analyst-1", "analyst-2", "reviewer-1", "reviewer-2", "admin-1"))
    assert "<caption>2 users</caption>" in reviewers
    assert '<option value="reviewer" selected>' in reviewers
    assert ">analyst-1</a>" not in reviewers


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


def test_every_admin_form_carries_a_csrf_token(admin: FlaskClient) -> None:
    _create(admin)
    pages = [admin.get(path).text for path in ("/admin/users", "/admin/users/new", "/admin/users/asha")]

    forms = [form for page in pages for form in re.findall(r"<form\b.*?</form>", page, re.DOTALL) if 'method="post"' in form]

    assert len(forms) >= 5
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
    assert 'data-kind="spend"' in page


def test_a_price_set_on_the_page_prices_the_calls_made_since_its_day(admin: FlaskClient, db_engine: Engine) -> None:
    _spent(db_engine)

    saved = admin.post("/admin/prices", data={"model": "openai/gpt-oss-20b", "input": "0.10", "output": "0.50", "effective_from": "2026-01-01", "csrf_token": csrf_token(admin)}, follow_redirects=True)

    assert "Price saved for openai/gpt-oss-20b." in saved.text
    assert "$0.70" in saved.text  # 2M in at $0.10, 1M out at $0.50
    assert "These models were called but have no price" not in saved.text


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
