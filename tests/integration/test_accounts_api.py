"""Accounts through the real API: an admin creates a user, who signs in with the emailed temporary
password, is held to changing it, and can then work; a change to the account takes effect on its
very next call. The API, not the UI, enforces all of it."""

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from verikyb.llm.gateway import LLMGateway, LLMUnavailableError, ModelTask
from verikyb.observability.spend import SPEND, Call, SpendContext

ADMIN = {"X-User-Id": "admin-1", "X-Persona": "admin"}
NEW = {"username": "asha", "email": "asha@example.com", "full_name": "Asha Rao", "role": "analyst"}
OWN_PASSWORD = "a phrase only she knows"


class Outbox:
    """A mailer that keeps what it is asked to send."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send(self, to: str, subject: str, body: str) -> None:
        self.sent.append((to, subject, body))


def _as(username: str, role: str) -> dict[str, str]:
    return {"X-User-Id": username, "X-Persona": role}


async def _create(http: httpx.AsyncClient, **changes: str) -> dict[str, Any]:
    created = await http.post("/admin/accounts", headers=ADMIN, json=NEW | changes)
    assert created.status_code == 201, created.text
    issued: dict[str, Any] = created.json()
    return issued


@pytest.mark.anyio
async def test_a_new_user_signs_in_changes_the_temporary_password_then_works(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        issued = await _create(http)
        temporary = issued["temporary_password"]  # no email server here: the admin is given it
        assert (issued["emailed"], issued["account"]["must_change_password"]) == (False, True)
        assert "VERIKYB_SMTP_HOST" in issued["email_error"]

        signed_in = await http.post("/auth/sign-in", json={"username": "Asha", "password": temporary})
        held = await http.get("/requests", headers=_as("asha", "analyst"))
        changed = await http.post("/auth/password", json={"username": "asha", "current_password": temporary, "new_password": OWN_PASSWORD})
        working = await http.get("/requests", headers=_as("asha", "analyst"))

    assert signed_in.status_code == 200
    assert (held.status_code, held.json()["detail"]) == (403, "asha must choose a new password first")
    assert changed.json()["must_change_password"] is False
    assert working.status_code == 200


@pytest.mark.anyio
async def test_with_an_email_server_the_password_goes_by_email_and_never_back_to_the_admin(open_api: Callable[..., Any]) -> None:
    outbox = Outbox()
    api = open_api(public_url="https://kyb.example.com")
    async with api as http:
        api.app.state.mailer = outbox
        issued = await _create(http)
        reset = (await http.post("/admin/accounts/asha/reset-password", headers=ADMIN)).json()

    assert (issued["emailed"], issued["temporary_password"], reset["emailed"], reset["temporary_password"]) == (True, None, True, None)
    [(to, subject, body), (_, reset_subject, reset_body)] = outbox.sent
    assert (to, subject, reset_subject) == ("asha@example.com", "Your VeriKYB account", "Your VeriKYB password was reset")
    assert "Sign in at https://kyb.example.com/login with:" in body
    assert "Username: asha" in body
    temporary = body.split("Temporary password: ")[1].split()[0]
    assert len(temporary) == 16
    assert temporary not in reset_body  # a reset issues a new one


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("change", "status", "detail"),
    [
        ({"active": False}, 401, "asha is not an active account"),
        ({"role": "reviewer"}, 403, "asha's role is now reviewer, not analyst: sign in again"),
    ],
)
async def test_a_change_to_the_account_takes_effect_on_its_next_call(open_api: Callable[..., Any], change: dict[str, Any], status: int, detail: str) -> None:
    async with open_api() as http:
        issued = await _create(http)
        await http.post("/auth/password", json={"username": "asha", "current_password": issued["temporary_password"], "new_password": OWN_PASSWORD})
        assert (await http.get("/requests", headers=_as("asha", "analyst"))).status_code == 200

        await http.patch("/admin/accounts/asha", headers=ADMIN, json=change)
        refused = await http.get("/requests", headers=_as("asha", "analyst"))

    assert (refused.status_code, refused.json()["detail"]) == (status, detail)


@pytest.mark.anyio
async def test_a_deleted_account_is_refused_and_its_name_stays_taken(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        await _create(http)
        deleted = await http.delete("/admin/accounts/asha", headers=ADMIN)
        refused = await http.get("/requests", headers=_as("asha", "analyst"))
        again = await http.post("/admin/accounts", headers=ADMIN, json=NEW | {"email": "other@example.com"})
        listed = (await http.get("/admin/accounts", headers=ADMIN, params={"q": "asha"})).json()

    assert deleted.status_code == 204
    assert refused.status_code == 401
    assert (again.status_code, again.json()["detail"]) == (422, "the username asha is taken (by a current or a deleted account)")
    assert listed["total"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["analyst", "reviewer"])
async def test_only_an_admin_manages_accounts(open_api: Callable[..., Any], role: str) -> None:
    username = f"{role}-1"
    async with open_api() as http:
        listing = await http.get("/admin/accounts", headers=_as(username, role))
        creating = await http.post("/admin/accounts", headers=_as(username, role), json=NEW)

    assert (listing.status_code, creating.status_code) == (403, 403)


@pytest.mark.anyio
async def test_a_header_naming_another_role_than_the_accounts_is_refused(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        posing = await http.get("/admin/accounts", headers=_as("analyst-1", "admin"))  # an analyst claiming to be an admin

    assert (posing.status_code, posing.json()["detail"]) == (403, "analyst-1's role is now analyst, not admin: sign in again")


@pytest.mark.anyio
async def test_the_admin_sees_each_accounts_history(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        await _create(http)
        await http.post("/auth/sign-in", json={"username": "asha", "password": "wrong, very wrong"})
        await http.patch("/admin/accounts/asha", headers=ADMIN, json={"full_name": "Asha R."})
        events = (await http.get("/admin/accounts/asha/events", headers=ADMIN)).json()

    assert [(e["actor"], e["action"]) for e in events] == [("admin-1", "account_created"), ("system", "sign_in_refused"), ("admin-1", "account_changed")]


@pytest.mark.anyio
async def test_without_demo_mode_no_demo_account_is_offered_or_signed_in(open_api: Callable[..., Any]) -> None:
    async with open_api(demo_mode=False) as http:
        offered = await http.get("/auth/demo-accounts")
        refused = await http.post("/auth/demo-sign-in/analyst-1")

    assert offered.json() == []
    assert refused.status_code == 404


@pytest.mark.anyio
async def test_the_assignee_filter_lists_everyone_active_who_can_create_a_request(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        await _create(http)
        await http.patch("/admin/accounts/analyst-2", headers=ADMIN, json={"active": False})
        analysts = (await http.get("/accounts/analysts", headers=_as("reviewer-1", "reviewer"))).json()

    assert analysts == ["admin-1", "analyst-1", "asha"]


# What the models cost


@pytest.mark.anyio
async def test_the_admin_reads_the_spend_and_sets_a_price(open_api: Callable[..., Any]) -> None:
    api = open_api()
    async with api as http:
        ledger = api.app.state.spend
        token = SPEND.set(SpendContext("analyst-1", "chat", "KYB-01"))
        try:
            ledger.record(Call("chat", "openai/gpt-oss-20b", 2_000_000, 1_000_000, None, streamed=True, seconds=1.0))
        finally:
            SPEND.reset(token)
        before = (await http.get("/admin/spend", headers=ADMIN, params={"days": 7})).json()
        priced = await http.post("/admin/prices", headers=ADMIN, json={"model": "openai/gpt-oss-20b", "input_usd_per_million": 0.1, "output_usd_per_million": 0.5, "effective_from": "2026-01-01"})
        after = (await http.get("/admin/spend", headers=ADMIN, params={"days": 7})).json()
        refused = await http.post("/admin/prices", headers=ADMIN, json={"model": "x", "input_usd_per_million": -1, "output_usd_per_million": 0})

    assert (before["today"]["unpriced_calls"], before["unpriced_models"]) == (1, ["openai/gpt-oss-20b"])
    assert priced.status_code == 201
    assert after["today"]["cost_usd"] == pytest.approx(0.2 + 0.5)
    assert after["by_user"][0]["key"] == "analyst-1"
    assert refused.status_code == 422


@pytest.mark.anyio
@pytest.mark.parametrize(("method", "path"), [("GET", "/admin/spend"), ("GET", "/admin/prices"), ("POST", "/admin/prices"), ("GET", "/admin/models"), ("POST", "/admin/models/check")])
async def test_only_an_admin_sees_or_sets_what_the_models_cost(open_api: Callable[..., Any], method: str, path: str) -> None:
    async with open_api() as http:
        refused = await http.request(method, path, headers=_as("reviewer-1", "reviewer"), json={"model": "m", "input_usd_per_million": 1, "output_usd_per_million": 1})

    assert refused.status_code == 403


# Whether the language models answer

QUESTION = [{"role": "user", "content": "Reply with the word: ok"}]
VISION_CHAIN = frozenset({"vision", "vision-2", "vision-3", "vision-4", "vision-local"})  # the task's model and every fallback


@pytest.mark.anyio
async def test_the_admin_sees_whether_the_models_answer_by_the_last_call_made(open_api: Callable[..., Any], fake_gateway: Callable[..., LLMGateway]) -> None:
    gateway = fake_gateway(failing=VISION_CHAIN)
    async with open_api(llm=gateway) as http:
        unused = (await http.get("/admin/models", headers=ADMIN)).json()
        with pytest.raises(LLMUnavailableError):
            await gateway.complete(ModelTask.VISION, QUESTION)
        refused = (await http.get("/admin/models", headers=ADMIN)).json()
        await gateway.complete(ModelTask.CHAT, QUESTION)
        working = (await http.get("/admin/models", headers=ADMIN)).json()

    assert unused == {"working": None, "problem": None, "at": None}
    assert (refused["working"], refused["problem"]) == (False, "the model provider had an error of its own")
    assert (working["working"], working["problem"]) == (True, None)


@pytest.mark.anyio
async def test_the_check_asks_every_tasks_model_and_says_which_answered(open_api: Callable[..., Any], fake_gateway: Callable[..., LLMGateway]) -> None:
    async with open_api(llm=fake_gateway(failing=VISION_CHAIN)) as http:
        checks = {c["task"]: c for c in (await http.post("/admin/models/check", headers=ADMIN)).json()}

    assert set(checks) == set(ModelTask)
    assert {task: c["problem"] for task, c in checks.items()} == {"extraction": None, "reasoning": None, "chat": None, "vision": "the model provider had an error of its own"}
    assert checks["vision"]["model"] is None
    assert all(checks[task]["model"] for task in ("extraction", "reasoning", "chat"))


@pytest.mark.anyio
async def test_a_service_started_without_its_models_has_nothing_to_check(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        status = (await http.get("/admin/models", headers=ADMIN)).json()
        checks = await http.post("/admin/models/check", headers=ADMIN)

    assert status["working"] is None
    assert (checks.status_code, checks.json()) == (200, [])


# How much one run may use


@pytest.mark.anyio
async def test_the_admin_sets_the_run_limits_and_sees_each_change(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        before = (await http.get("/admin/run-limits", headers=ADMIN)).json()
        changed = await http.put("/admin/run-limits", headers=ADMIN, json={"run_tokens": 150_000, "run_llm_calls": before["current"]["run_llm_calls"]})
        refused = await http.put("/admin/run-limits", headers=ADMIN, json={"run_tokens": 10, "run_llm_calls": 5})

    assert before["current"] == before["defaults"]
    assert changed.json()["current"]["run_tokens"] == 150_000
    assert [(c["key"], c["old_value"], c["new_value"], c["set_by"]) for c in changed.json()["history"]] == [("run_tokens", None, 150_000, "admin-1")]
    assert refused.status_code == 422


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_only_an_admin_sees_or_sets_the_run_limits(open_api: Callable[..., Any], method: str) -> None:
    async with open_api() as http:
        refused = await http.request(method, "/admin/run-limits", headers=_as("analyst-1", "analyst"), json={"run_tokens": 1_000_000, "run_llm_calls": 100})

    assert refused.status_code == 403


# The overall reports and exports


@pytest.mark.anyio
async def test_the_admin_reads_the_overview_and_downloads_both_exports(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        created = await http.post("/requests", headers=_as("analyst-1", "analyst"), data={"customer_name": "Calder & Finch Payments Ltd", "jurisdiction": "GB", "company_number": "99000105"})
        assert created.status_code == 202
        overview = (await http.get("/admin/overview", headers=ADMIN, params={"days": 7})).json()
        requests_csv = await http.get("/admin/exports/requests.csv", headers=ADMIN, params={"days": 7})
        chat = await http.get("/admin/exports/chat.jsonl", headers=ADMIN, params={"days": 7})

    assert overview["created"] == 1
    assert overview["analysts"][0]["user"] == "analyst-1"
    assert requests_csv.headers["content-type"].startswith("text/csv")
    assert 'filename="verikyb-requests-7d.csv"' in requests_csv.headers["content-disposition"]
    assert requests_csv.text.splitlines()[1].startswith("KYB-01,Calder & Finch Payments Ltd")
    assert chat.headers["content-type"].startswith("application/x-ndjson")
    assert chat.text == ""  # nobody has asked the chat anything


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/admin/overview", "/admin/exports/requests.csv", "/admin/exports/chat.jsonl"])
async def test_only_an_admin_reads_the_reports_or_exports(open_api: Callable[..., Any], path: str) -> None:
    async with open_api() as http:
        refused = await http.get(path, headers=_as("reviewer-1", "reviewer"))

    assert refused.status_code == 403
