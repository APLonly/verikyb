"""Who is signed in. Accounts live in the API's database; the UI keeps, in its signed session
cookie, a snapshot of the account as it was at sign-in.

On every request the account is checked with the API: one deleted, deactivated, given another role
or a new password since (its `auth_version` moved on) is signed out at once. When the API cannot be
reached the snapshot stands in, so a short outage does not sign everyone out; the pages then say
the API is unavailable, as before, and the API itself still refuses anything the account may no
longer do.

The UI only says who is acting; the API decides what they may do.
"""

from dataclasses import dataclass
from typing import Any, ClassVar, Self

from flask import session
from flask.typing import ResponseReturnValue
from flask_login import LoginManager, current_user, login_user

from verikyb.accounts.models import Account
from verikyb.models import Persona
from verikyb.web.api_client import ApiClient, ApiUnavailableError, get_api_client

SNAPSHOT = "account"


@dataclass(frozen=True)
class User:
    """A signed-in person, with the members Flask-Login expects."""

    id: str
    persona: Persona
    full_name: str = ""
    auth_version: int = 1
    must_change_password: bool = False
    is_demo: bool = False
    is_authenticated: ClassVar[bool] = True
    is_active: ClassVar[bool] = True
    is_anonymous: ClassVar[bool] = False

    def get_id(self) -> str:
        return self.id

    # What the pages offer; the API decides. An admin may do an analyst's and a reviewer's work too.

    @property
    def can_prepare(self) -> bool:
        """An analyst's work: create requests, confirm companies, correct answers."""
        return self.persona in (Persona.ANALYST, Persona.ADMIN)

    @property
    def can_review(self) -> bool:
        """A reviewer's work: clear flags, decide, sign off."""
        return self.persona in (Persona.REVIEWER, Persona.ADMIN)

    @classmethod
    def of(cls, account: Account) -> Self:
        return cls(account.username, account.role, account.full_name, account.auth_version, account.must_change_password, account.is_demo)

    def snapshot(self) -> dict[str, Any]:
        return {"id": self.id, "persona": self.persona.value, "full_name": self.full_name, "auth_version": self.auth_version, "must_change_password": self.must_change_password, "is_demo": self.is_demo}


login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message = "Sign in to continue."
login_manager.login_message_category = "info"


def load_user(user_id: str) -> User | None:
    """The session's account, checked with the API; None signs the session out."""
    saved = session.get(SNAPSHOT)
    if not isinstance(saved, dict) or saved.get("id") != user_id:
        return None
    try:
        account = get_api_client().account(user_id)
    except ApiUnavailableError:
        return User(saved["id"], Persona(saved["persona"]), saved["full_name"], saved["auth_version"], saved["must_change_password"], saved["is_demo"])
    if account is None or not account.active or account.auth_version != saved.get("auth_version"):
        session.clear()  # nothing of the ended session carries over
        return None
    user = User.of(account)
    session[SNAPSHOT] = user.snapshot()  # a name or a flag changed without ending the session
    return user


login_manager.user_loader(load_user)


def start_session(account: Account) -> None:
    """Signs the account in, on a fresh session: nothing of a previous user's carries over."""
    session.clear()
    user = User.of(account)
    login_user(user)
    session[SNAPSHOT] = user.snapshot()


def require_sign_in() -> ResponseReturnValue | None:
    """A blueprint's `before_request`: sends a visitor who is not signed in to sign in first,
    and back to the page they asked for afterwards."""
    if current_user.is_authenticated:
        return None
    response: ResponseReturnValue = login_manager.unauthorized()
    return response


def user_api() -> ApiClient:
    """The API client, acting as the signed-in user: what every page that acts calls."""
    if not current_user.is_authenticated:
        raise RuntimeError("user_api() needs a signed-in user: guard the view with require_sign_in")
    return get_api_client().acting_as(current_user.id, current_user.persona)
