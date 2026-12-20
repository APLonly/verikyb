"""Signing in and out, and changing one's password.

Signing in takes a username and password, checked by the API (which locks an account after five
wrong passwords in a row). In demo mode the page also offers the demo accounts, one button each,
and the header switches between them. An account still on its temporary password goes to choose
its own before any other page.

After signing in, the visitor goes back to the page they asked for, but only to a path on this
site: `next` comes from the URL, so anything else would let a link send them to another site
that looks like this one (an open redirect).
"""

import time
from collections.abc import Iterator
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask.typing import ResponseReturnValue
from flask_login import current_user, logout_user

from verikyb.accounts.models import Account
from verikyb.api.auth import TOKEN_NEEDED
from verikyb.web.api_client import ApiError, ApiRejectedError, get_api_client
from verikyb.web.users import start_session

bp = Blueprint("auth", __name__)
DEMO_CACHE, DEMO_CACHE_SECONDS = "verikyb_demo_accounts", 30.0
OPEN_WHILE_CHANGING = frozenset({"auth.change_password", "auth.sign_out", "auth.login", "auth.sign_in", "static", "home.index"})


class _DemoAccounts:
    """The demo accounts, asked of the API only if a page shows them (the sign-in page, and the
    header's switcher for a demo account), and kept for DEMO_CACHE_SECONDS: they rarely change,
    and an API that cannot be reached is not asked again on every page meanwhile."""

    def __init__(self) -> None:
        self._accounts: list[Account] | None = None

    def _load(self) -> list[Account]:
        if self._accounts is None:
            self._accounts = []
            if current_app.extensions["verikyb_settings"].demo:
                cached = current_app.extensions.get(DEMO_CACHE)
                if cached is not None and cached[0] > time.monotonic():
                    self._accounts = cached[1]
                else:
                    with suppress(ApiError):  # the page still renders; it says the API is unavailable where it matters
                        self._accounts = get_api_client().demo_accounts()
                    current_app.extensions[DEMO_CACHE] = (time.monotonic() + DEMO_CACHE_SECONDS, self._accounts)
        return self._accounts

    def __bool__(self) -> bool:
        return bool(self._load())

    def __iter__(self) -> Iterator[Account]:
        return iter(self._load())


@bp.app_context_processor
def _demo_accounts() -> dict[str, Any]:
    """In demo mode, the sign-in page and a demo account's header list the demo accounts."""
    return {"demo_accounts": _DemoAccounts()}


@bp.before_app_request
def _temporary_password_first() -> ResponseReturnValue | None:
    """An account on a temporary password chooses its own before doing anything else."""
    if current_user.is_authenticated and current_user.must_change_password and request.endpoint not in OPEN_WHILE_CHANGING:
        return redirect(url_for("auth.change_password", next=request.full_path.rstrip("?")))
    return None


@bp.get("/login")
def login() -> str:
    return render_template("auth/login.html", next=safe_next(request.args.get("next")), error=None, username="")


@bp.post("/login")
def sign_in() -> ResponseReturnValue:
    """A username and password; or, in demo mode, a demo account's button (also from the header,
    to switch). A refusal comes back with the API's reason, which never says whether the name exists."""
    target = safe_next(request.form.get("next"))
    api = get_api_client()
    demo = request.form.get("user_id")
    username = request.form.get("username", "").strip()
    try:
        account = api.demo_sign_in(demo) if demo is not None else api.sign_in(username, request.form.get("password", ""))
    except ApiRejectedError as error:
        if error.reason == TOKEN_NEEDED:
            raise  # the deployment's fault, not the person's: the app's "API not connected" page
        message = "Choose one of the demo users." if demo is not None else error.reason[:1].upper() + error.reason[1:] + "."
        return render_template("auth/login.html", next=target, error=message, username=username), 401 if demo is None else 400
    start_session(account)
    if account.must_change_password:
        return redirect(url_for("auth.change_password", next=target))
    return redirect(target)


@bp.route("/account/password", methods=["GET", "POST"])
def change_password() -> ResponseReturnValue:
    """One's own new password: the current (or temporary) one, then the new one twice. Every other
    session of the account ends; this one carries on, with the new password."""
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))
    target = safe_next(request.values.get("next"))
    if request.method == "GET":
        return render_template("auth/password.html", next=target, error=None)
    new, again = request.form.get("new_password", ""), request.form.get("confirm_password", "")
    if new != again:
        return render_template("auth/password.html", next=target, error="The two new passwords differ."), 422
    try:
        account = get_api_client().change_password(current_user.id, request.form.get("current_password", ""), new)
    except ApiRejectedError as error:
        reason = "The current password is wrong." if error.status_code == 401 else error.reason[:1].upper() + error.reason[1:] + "."
        return render_template("auth/password.html", next=target, error=reason), error.status_code
    start_session(account)
    flash("Your password has been changed.", "success")
    return redirect(target)


@bp.post("/logout")
def sign_out() -> ResponseReturnValue:
    """POST only, behind the CSRF check: a link elsewhere cannot sign anyone out."""
    logout_user()
    session.clear()
    return redirect(url_for("home.index"))


def safe_next(target: str | None) -> str:
    """Where to go after signing in: a path on this site, or the home page.

    A path starts with one "/" and names no scheme or host. Backslashes and control characters
    are refused outright: browsers read "/\\evil.example" as "//evil.example", and drop tabs and
    newlines, so "/\t/evil.example" would become another site."""
    if not target or any(c == "\\" or not c.isprintable() or c.isspace() for c in target):
        return url_for("home.index")
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//"):
        return url_for("home.index")
    return target
