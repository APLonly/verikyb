"""Demo sign-in and the persona switcher, CSRF on every form and HTMX request, and the sign-in
redirect that follows only paths on this site."""

import re
from collections.abc import Iterator

import httpx
import pytest
from flask import Flask, jsonify
from flask.testing import FlaskClient
from flask.typing import ResponseReturnValue
from pydantic import SecretStr

from verikyb.settings import Settings
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app
from verikyb.web.users import DEMO_USERS, require_sign_in, user_api

SETTINGS = Settings(web_secret_key=SecretStr("test-secret"), web_secure_cookies=False)
TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')


def _app(settings: Settings = SETTINGS) -> Flask:
    """The web app, its API answering every health check, with one page that needs a signed-in
    user and says who it would tell the API is acting."""
    api = ApiClient(httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"status": "ok", "version": "1"}))))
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

    for user in DEMO_USERS.values():
        assert f'value="{user.id}"' in page
    assert {user.persona for user in DEMO_USERS.values()} == {"analyst", "reviewer", "admin"}
    assert sum(user.persona == "reviewer" for user in DEMO_USERS.values()) >= 2  # for the second review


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
