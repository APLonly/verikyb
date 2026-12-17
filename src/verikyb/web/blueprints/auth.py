"""Demo sign-in and sign-out. Signing in as another user, from the header, is the persona switcher.

After signing in, the visitor goes back to the page they asked for, but only to a path on this
site: `next` comes from the URL, so anything else would let a link send them to another site
that looks like this one (an open redirect).
"""

from typing import Any
from urllib.parse import urlsplit

from flask import Blueprint, redirect, render_template, request, session, url_for
from flask.typing import ResponseReturnValue
from flask_login import login_user, logout_user

from verikyb.web.users import DEMO_USERS

bp = Blueprint("auth", __name__)


@bp.app_context_processor
def _demo_users() -> dict[str, Any]:
    """Every page's header lists the demo users, to switch between them."""
    return {"demo_users": list(DEMO_USERS.values())}


@bp.get("/login")
def login() -> str:
    return render_template("auth/login.html", next=safe_next(request.args.get("next")), error=None)


@bp.post("/login")
def sign_in() -> ResponseReturnValue:
    """Signs in as the chosen demo user, also when someone is signed in already (switching)."""
    user = DEMO_USERS.get(request.form.get("user_id", ""))
    target = safe_next(request.form.get("next"))
    if user is None:
        return render_template("auth/login.html", next=target, error="Choose one of the demo users."), 400
    session.clear()  # nothing of the previous user's carries over
    login_user(user)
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
