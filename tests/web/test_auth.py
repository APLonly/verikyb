"""Signing in with a username and password, the temporary password that must be changed first,
sessions that end when the account changes, demo sign-in and the persona switcher, CSRF on every
form and HTMX request, and the sign-in redirect that follows only paths on this site.

The UI runs against a small fake API here, holding its accounts in memory, so each rule of the UI
is tested alone; the API's own rules are tested against the real one (tests/Unit/test_accounts.py,
tests/integration/test_accounts_api.py)."""

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from flask import Flask, jsonify
from flask.testing import FlaskClient
from flask.typing import ResponseReturnValue
from pydantic import SecretStr

from verikyb.accounts.store import DEMO_USERS
from verikyb.settings import Settings
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app
from verikyb.web.users import require_sign_in, user_api

SETTINGS = Settings(web_secret_key=SecretStr("test-secret"), web_secure_cookies=False)
TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')


PASSWORD = "a long and memorable phrase"


def _account(username: str, role: str, **changes: Any) -> dict[str, Any]:
    account = {
        "username": username,
        "email": f"{username}@example.com",
        "full_name": username.title(),
        "role": role,
        "active": True,
        "is_demo": False,
        "must_change_password": False,
        "locked": False,
        "auth_version": 1,
        "created_at": datetime(2026, 12, 1, tzinfo=UTC).isoformat(),
        "created_by": "system",
        "last_login_at": None,
        "password_expires_at": None,
    }
    return account | changes


class FakeApi:
    """The routes the UI's sign-in uses, on accounts in memory: the demo ones, `asha` (an analyst
    with PASSWORD) and `admin` (an admin with PASSWORD). `down` makes every call fail to connect."""

    def __init__(self) -> None:
        self.accounts = {username: _account(username, role, is_demo=True) for username, role in DEMO_USERS}
        self.accounts |= {"asha": _account("asha", "analyst", full_name="Asha Rao"), "admin": _account("admin", "admin", full_name="Ada Admin")}
        self.passwords = {"asha": PASSWORD, "admin": PASSWORD}
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        path, body = request.url.path, json.loads(request.content or b"{}")
        if "username" in body:
            body["username"] = body["username"].strip().lower()  # as the API reads it
        if path == "/auth/demo-accounts":
            return httpx.Response(200, json=[a for a in self.accounts.values() if a["is_demo"]])
        if path.startswith("/auth/demo-sign-in/"):
            account = self.accounts.get(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=account) if account and account["is_demo"] else httpx.Response(404, json={"detail": "no demo account"})
        if path.startswith("/auth/accounts/"):
            account = self.accounts.get(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=account) if account else httpx.Response(404, json={"detail": "no account"})
        if path == "/auth/sign-in":
            if self.passwords.get(body["username"]) != body["password"] or not self.accounts[body["username"]]["active"]:
                return httpx.Response(401, json={"detail": "the username or password is wrong"})
            return httpx.Response(200, json=self.accounts[body["username"]])
        if path == "/auth/password":
            if self.passwords.get(body["username"]) != body["current_password"]:
                return httpx.Response(401, json={"detail": "the username or password is wrong"})
            if len(body["new_password"]) < 12:
                return httpx.Response(422, json={"detail": "use at least 12 characters"})
            self.passwords[body["username"]] = body["new_password"]
            account = self.accounts[body["username"]]
            account.update(must_change_password=False, auth_version=account["auth_version"] + 1)
            return httpx.Response(200, json=account)
        if path == "/requests":  # the first page, once signed in
            return httpx.Response(200, json={"requests": []})
        return httpx.Response(404, json={"detail": f"this fake API has no {path}"})


def _app(settings: Settings = SETTINGS, fake: FakeApi | None = None) -> Flask:
    """The web app on a fake API, with one page that needs a signed-in user and says who it would
    tell the API is acting."""
    api = ApiClient(httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(fake or FakeApi())))
    app = create_app(settings, api_client=api)

    @app.route("/acting", methods=["GET", "POST"])
    def acting() -> ResponseReturnValue:
        refused = require_sign_in()
        return refused if refused is not None else jsonify(user_api()._headers)

    return app


@pytest.fixture
def web() -> Iterator[FlaskClient]:
    with _app().test_client() as client:
        yield client


def _token(web: FlaskClient, path: str = "/login") -> str:
    found = TOKEN.search(web.get(path).text)
    assert found, f"{path} has no CSRF token"
    return found.group(1)


def _sign_in(web: FlaskClient, user_id: str, next_path: str = "") -> FlaskClient:
    response = web.post("/login", data={"user_id": user_id, "next": next_path, "csrf_token": _token(web)})
    assert response.status_code == 302, response.text
    return web


# Signing in and switching persona


def test_the_sign_in_page_offers_every_persona(web: FlaskClient) -> None:
    page = web.get("/login").text

    for username, _ in DEMO_USERS:
        assert f'value="{username}"' in page
    assert {role for _, role in DEMO_USERS} == {"analyst", "reviewer", "admin"}
    assert sum(role == "reviewer" for _, role in DEMO_USERS) >= 2  # for the second review


def test_a_demo_user_signs_in_and_the_header_switches_persona(web: FlaskClient) -> None:
    _sign_in(web, "analyst-1")
    assert web.get("/acting").json == {"X-User-Id": "analyst-1", "X-Persona": "analyst"}
    assert '<option value="analyst-1" selected>analyst-1 (analyst)</option>' in web.get("/").text

    switched = web.post("/login", data={"user_id": "reviewer-1", "next": "/acting", "csrf_token": _token(web, "/")})

    assert (switched.status_code, switched.location) == (302, "/acting")
    assert web.get("/acting").json == {"X-User-Id": "reviewer-1", "X-Persona": "reviewer"}
    assert '<option value="reviewer-1" selected>reviewer-1 (reviewer)</option>' in web.get("/").text


def test_the_switcher_comes_back_to_the_page_it_was_used_on(web: FlaskClient) -> None:
    _sign_in(web, "analyst-1")

    page = web.get("/?tab=report").text

    assert '<input type="hidden" name="next" value="/?tab=report">' in page


def test_an_unknown_user_is_not_signed_in(web: FlaskClient) -> None:
    refused = web.post("/login", data={"user_id": "mallory", "csrf_token": _token(web)})

    assert refused.status_code == 400
    assert "Choose one of the demo users." in refused.text
    assert web.get("/acting").status_code == 302  # still signed out


def test_a_page_that_needs_a_user_sends_a_visitor_to_sign_in_and_back(web: FlaskClient) -> None:
    sent = web.get("/acting?x=1")

    assert sent.status_code == 302
    assert sent.location == "/login?next=%2Facting%3Fx%3D1"
    assert 'name="next" value="/acting?x=1"' in web.get(sent.location).text
    assert _sign_in(web, "admin-1", "/acting?x=1").get("/acting").json == {"X-User-Id": "admin-1", "X-Persona": "admin"}


def test_signing_out_is_a_post_and_ends_the_session(web: FlaskClient) -> None:
    _sign_in(web, "reviewer-2")

    assert web.get("/logout").status_code == 405  # a link elsewhere cannot sign anyone out
    out = web.post("/logout", data={"csrf_token": _token(web, "/")})

    assert (out.status_code, out.location) == (302, "/")
    assert web.get("/acting").status_code == 302
    assert "Signed in as" not in web.get("/").text


def test_without_a_user_the_page_cannot_act_for_anyone() -> None:
    app = _app()
    with app.test_request_context(), pytest.raises(RuntimeError, match="needs a signed-in user"):
        user_api()


# CSRF


def test_every_form_that_posts_carries_a_csrf_token(web: FlaskClient) -> None:
    pages = [web.get("/login").text, web.get("/").text, _sign_in(web, "analyst-1").get("/").text]

    forms = [form for page in pages for form in re.findall(r"<form\b.*?</form>", page, re.DOTALL) if 'method="post"' in form]

    assert len(forms) >= 3  # sign in, switch persona, sign out
    assert all(TOKEN.search(form) for form in forms)


def test_every_htmx_request_carries_the_token_as_a_header(web: FlaskClient) -> None:
    page = web.get("/").text

    header = re.search(r"<body[^>]*hx-headers='\{\"X-CSRFToken\": \"([^\"]+)\"\}'", page)
    assert header, "the body does not give HTMX the token"
    assert "htmx.org@2.0.11/dist/htmx.min.js" in page
    assert 'integrity="sha384-' in page.split("htmx.org@2.0.11")[1].split(">")[0]


@pytest.mark.parametrize("token", [None, "forged", "header"])
def test_a_post_without_a_valid_token_is_refused(web: FlaskClient, token: str | None) -> None:
    _sign_in(web, "analyst-1")
    good = _token(web, "/")

    if token == "header":  # as HTMX sends it: the header, no form field
        answered = web.post("/acting", headers={"X-CSRFToken": good, "HX-Request": "true"})
        assert answered.status_code == 200
        return
    refused = web.post("/acting", data={"csrf_token": token} if token else {}, headers={"HX-Request": "true"})

    assert refused.status_code == 400
    assert "This form has expired or did not come from this site." in refused.text


def test_a_token_from_another_session_is_refused() -> None:
    first, second = _app().test_client(), _app().test_client()
    stolen = _token(first)

    refused = second.post("/login", data={"user_id": "analyst-1", "csrf_token": stolen})

    assert refused.status_code == 400


# The redirect after signing in


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/login",
        "//evil.example/login",
        "/\\evil.example",
        "\\\\evil.example",
        "/\t/evil.example",  # browsers drop tabs: this would be //evil.example
        "/\n/evil.example",
        "javascript:alert(1)",
        "evil.example",
        "http:/evil.example",
        "",
    ],
)
def test_the_sign_in_redirect_follows_local_paths_only(web: FlaskClient, target: str) -> None:
    signed_in = web.post("/login", data={"user_id": "analyst-1", "next": target, "csrf_token": _token(web)})

    assert (signed_in.status_code, signed_in.location) == (302, "/")


@pytest.mark.parametrize("target", ["/acting", "/requests/KYB-01?tab=report", "/acting#done"])
def test_a_local_path_is_followed(web: FlaskClient, target: str) -> None:
    signed_in = web.post("/login", data={"user_id": "analyst-1", "next": target, "csrf_token": _token(web)})

    assert signed_in.location == target


def test_a_hostile_next_in_the_link_is_dropped_before_the_page(web: FlaskClient) -> None:
    page = web.get("/login?next=//evil.example").text

    assert 'name="next" value="/"' in page
    assert "evil.example" not in page


# The session cookie


def test_the_session_cookie_is_signed_http_only_same_site_and_secure() -> None:
    web = _app(SETTINGS.model_copy(update={"web_secure_cookies": True})).test_client()

    signed_in = web.post("/login", data={"user_id": "analyst-1", "csrf_token": _token(web)}, base_url="https://localhost")

    cookie = signed_in.headers["Set-Cookie"]
    assert all(part in cookie for part in ("HttpOnly", "SameSite=Lax", "Secure"))


def test_without_a_secret_key_each_process_signs_with_its_own(caplog: pytest.LogCaptureFixture) -> None:
    settings = Settings(web_secret_key=None)

    keys = {_app(settings).config["SECRET_KEY"] for _ in range(2)}

    assert len(keys) == 2
    assert "VERIKYB_WEB_SECRET_KEY is not set" in caplog.text
    assert _app().config["SECRET_KEY"] == "test-secret"


# Signing in with a username and password


def _password_sign_in(web: FlaskClient, username: str, password: str, next_path: str = "") -> Any:
    return web.post("/login", data={"username": username, "password": password, "next": next_path, "csrf_token": _token(web)})


def test_a_username_and_password_sign_in_and_act_as_that_account(web: FlaskClient) -> None:
    signed_in = _password_sign_in(web, "  Asha ", PASSWORD, "/acting")

    assert (signed_in.status_code, signed_in.location) == (302, "/acting")
    assert web.get("/acting").json == {"X-User-Id": "asha", "X-Persona": "analyst"}


def test_a_wrong_password_is_refused_with_the_apis_reason_and_the_name_kept(web: FlaskClient) -> None:
    refused = _password_sign_in(web, "asha", "not it at all, sorry")

    assert refused.status_code == 401
    assert "The username or password is wrong." in refused.text
    assert 'name="username" value="asha"' in refused.text  # not typed again
    assert "not it at all" not in refused.text  # the password never comes back
    assert web.get("/acting").status_code == 302


def test_a_real_account_sees_its_name_and_the_password_link_not_the_switcher(web: FlaskClient) -> None:
    _password_sign_in(web, "asha", PASSWORD)

    page = web.get("/").text

    assert "Signed in as Asha Rao (analyst)" in page
    assert 'href="/account/password"' in page
    assert 'aria-label="Switch persona"' not in page


def test_only_an_admin_sees_the_admin_console_link() -> None:
    fake = FakeApi()
    analyst, admin = _app(fake=fake).test_client(), _app(fake=fake).test_client()
    _password_sign_in(analyst, "asha", PASSWORD)
    _password_sign_in(admin, "admin", PASSWORD)

    assert 'href="/admin/"' not in analyst.get("/").text
    assert 'href="/admin/"' in admin.get("/").text
    assert analyst.get("/admin/users").status_code == 403


# A temporary password comes first


def test_a_temporary_password_must_be_changed_before_any_other_page() -> None:
    fake = FakeApi()
    fake.accounts["asha"]["must_change_password"] = True
    web = _app(fake=fake).test_client()

    signed_in = _password_sign_in(web, "asha", PASSWORD, "/acting")
    assert signed_in.location == "/account/password?next=/acting"
    assert web.get("/acting").location == "/account/password?next=/acting"  # every page sends it back
    assert "You signed in with a temporary password." in web.get("/account/password").text

    changed = web.post("/account/password", data={"current_password": PASSWORD, "new_password": "my own long phrase", "confirm_password": "my own long phrase", "next": "/acting", "csrf_token": _token(web, "/account/password")})

    assert (changed.status_code, changed.location) == (302, "/acting")
    assert web.get("/acting").json == {"X-User-Id": "asha", "X-Persona": "analyst"}  # the session carried on, at the new version


@pytest.mark.parametrize(
    ("form", "status", "message"),
    [
        ({"current_password": PASSWORD, "new_password": "my own long phrase", "confirm_password": "another phrase"}, 422, "The two new passwords differ."),
        ({"current_password": "wrong", "new_password": "my own long phrase", "confirm_password": "my own long phrase"}, 401, "The current password is wrong."),
        ({"current_password": PASSWORD, "new_password": "short", "confirm_password": "short"}, 422, "Use at least 12 characters."),
    ],
)
def test_a_password_change_that_cannot_be_made_says_why(web: FlaskClient, form: dict[str, str], status: int, message: str) -> None:
    _password_sign_in(web, "asha", PASSWORD)

    refused = web.post("/account/password", data=form | {"csrf_token": _token(web, "/account/password")})

    assert refused.status_code == status
    assert message in refused.text


def test_the_password_page_needs_someone_signed_in(web: FlaskClient) -> None:
    assert web.get("/account/password").location == "/login?next=/account/password"


# Sessions end when the account changes


@pytest.mark.parametrize("change", [{"active": False}, {"auth_version": 2}, None], ids=["deactivated", "new password elsewhere", "deleted"])
def test_a_session_ends_on_the_next_page_once_its_account_changes(change: dict[str, Any] | None) -> None:
    fake = FakeApi()
    web = _app(fake=fake).test_client()
    _password_sign_in(web, "asha", PASSWORD)
    assert web.get("/acting").status_code == 200

    if change is None:
        del fake.accounts["asha"]
    else:
        fake.accounts["asha"].update(change)

    assert web.get("/acting").status_code == 302  # back to sign in
    assert "Signed in as" not in web.get("/").text


def test_while_the_api_is_down_a_session_carries_on_from_what_it_remembers() -> None:
    fake = FakeApi()
    web = _app(fake=fake).test_client()
    _password_sign_in(web, "asha", PASSWORD)

    fake.down = True

    assert web.get("/acting").json == {"X-User-Id": "asha", "X-Persona": "analyst"}  # still asha; the API refuses what it must
