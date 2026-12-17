"""Who is acting, and whether their persona may do it.

The web UI signs people in and passes the user and persona on every call, as the `X-User-Id` and
`X-Persona` headers. Each route states which personas may use it, so the API decides who may do
what even if a check in the UI is missed: the UI only hides what the API would refuse anyway.
"""

from collections.abc import Callable
from typing import Annotated

from fastapi import Header, HTTPException, status

from verikyb.models import DomainModel, Persona


class Actor(DomainModel):
    user_id: str
    persona: Persona


def acting_as(*allowed: Persona) -> Callable[..., Actor]:
    """A dependency that returns the caller, or refuses them: 401 without a user or persona, 403
    with a persona not allowed here, an unknown one included. The allowed personas are written
    into the route's documentation from the same list the check uses.

    Routes take it as their first parameter: FastAPI resolves parameters in order, so the caller
    is refused before anything else about the call is looked at."""
    names = ", ".join(allowed)

    def actor(
        x_user_id: Annotated[str | None, Header(description="The signed-in user")] = None,
        x_persona: Annotated[str | None, Header(description=f"Allowed here: {names}", json_schema_extra={"enum": list(allowed)})] = None,
    ) -> Actor:
        user_id, persona = (x_user_id or "").strip(), (x_persona or "").strip()
        if not user_id or not persona:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "the X-User-Id and X-Persona headers are needed")
        if persona not in allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"a {persona} cannot do this; it needs: {names}")
        return Actor(user_id=user_id, persona=Persona(persona))

    return actor
