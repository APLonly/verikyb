"""Demo sign-in: a fixed set of users, at least one per persona, so a visitor can play every role.
Signing in as another user is the persona switcher.

The UI only says who is acting; the API decides what they may do. A deployment for real users
would put the organisation's identity provider here (not built); the API enforces personas
either way.
"""

from dataclasses import dataclass
from typing import ClassVar

from flask.typing import ResponseReturnValue
from flask_login import LoginManager, current_user

from verikyb.models import Persona
from verikyb.web.api_client import ApiClient, get_api_client


@dataclass(frozen=True)
class User:
    """A signed-in person, with the members Flask-Login expects."""

    id: str
    persona: Persona
    is_authenticated: ClassVar[bool] = True
    is_active: ClassVar[bool] = True
    is_anonymous: ClassVar[bool] = False

    def get_id(self) -> str:
        return self.id


DEMO_USERS = {
    user.id: user
    for user in (
        User("analyst-1", Persona.ANALYST),
        User("analyst-2", Persona.ANALYST),
        User("reviewer-1", Persona.REVIEWER),
        User("reviewer-2", Persona.REVIEWER),  # a high-risk approval needs a second, different reviewer
        User("admin-1", Persona.ADMIN),
    )
}

login_manager = LoginManager()
login_manager.user_loader(DEMO_USERS.get)  # a session naming a user who no longer exists is signed out
login_manager.login_view = "auth.login"
login_manager.login_message = "Sign in to continue."
login_manager.login_message_category = "info"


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
