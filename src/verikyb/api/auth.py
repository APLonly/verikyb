"""Who is acting, and whether their persona may do it.

The web UI signs people in and passes the user and persona on every call, as the `X-User-Id` and
`X-Persona` headers. Each route states which personas may use it, so the API enforces the rules
even if a check in the UI is missed.
"""

from collections.abc import Callable
from typing import Annotated

from fastapi import Header, HTTPException, status

from verikyb.models import DomainModel, Persona


class Actor(DomainModel):
    user_id: str
    persona: Persona


def acting_as(*allowed: Persona) -> Callable[..., Actor]:
    """A dependency that returns the caller, or refuses them: 401 without a user, 403 with a
    persona not allowed here. The allowed personas are written into the route's documentation."""
    names = ", ".join(allowed)

    def actor(
        x_user_id: Annotated[str | None, Header(description="The signed-in user")] = None,
        x_persona: Annotated[Persona | None, Header(description=f"Allowed here: {names}")] = None,
    ) -> Actor:
        user_id = (x_user_id or "").strip()
        if not user_id or x_persona is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "the X-User-Id and X-Persona headers are needed")
        if x_persona not in allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"a {x_persona} cannot do this; it needs: {names}")
        return Actor(user_id=user_id, persona=x_persona)

    return actor
