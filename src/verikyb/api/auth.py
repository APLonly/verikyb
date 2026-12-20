"""Who is acting, whether their persona may do it, and whether the call comes from the UI at all.

The web UI signs people in and passes the user and persona on every call, as the `X-User-Id` and
`X-Persona` headers. Each route states which personas may use it, so the API decides who may do
what even if a check in the UI is missed: the UI only hides what the API would refuse anyway.

Each call's user must be an active account in the database, with the role the header names; one
still on a temporary password may do nothing until it chooses its own. A deactivated, demoted or
deleted account is refused on its very next call, whatever its session in the UI says.

The API believes those headers because only the UI sends them. With `VERIKYB_API_TOKEN` set, every
call must first carry the token the UI shares (`Authorization: Bearer <token>`), so nothing else
that can reach the API can act as a user. It is checked in front of the whole app, before routing:
no route can forget it, and a call without it never reaches a route, its form or the API's own
documentation. Only `/health` stays open, for the container's health check; it says nothing about
any request.
"""

import hmac
from collections.abc import Callable
from typing import Annotated

from fastapi import Header, HTTPException, Request, status
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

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
        request: Request,
        x_user_id: Annotated[str | None, Header(description="The signed-in user")] = None,
        x_persona: Annotated[str | None, Header(description=f"Allowed here: {names}", json_schema_extra={"enum": list(allowed)})] = None,
    ) -> Actor:
        user_id, persona = (x_user_id or "").strip(), (x_persona or "").strip()
        if not user_id or not persona:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "the X-User-Id and X-Persona headers are needed")
        if persona not in allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"a {persona} cannot do this; it needs: {names}")
        account = request.app.state.accounts.find(user_id)
        if account is None or not account.active:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, f"{user_id} is not an active account")
        if account.role != persona:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"{user_id}'s role is now {account.role}, not {persona}: sign in again")
        if account.must_change_password:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"{user_id} must choose a new password first")
        return Actor(user_id=account.username, persona=account.role)

    return actor


OPEN_PATHS = frozenset({"/health"})
TOKEN_NEEDED = "a valid API token is needed"


class RequireToken:
    """ASGI middleware: every HTTP call (and WebSocket) but `OPEN_PATHS` carries the token, or is
    refused with 401 and `WWW-Authenticate: Bearer`. Compared as bytes in constant time: the
    response time does not tell how much of a guess was right, and a header with bytes that are
    not ASCII is a wrong token, never an error (`hmac.compare_digest` refuses such strings)."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._expected = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or scope["path"] in OPEN_PATHS or self._carries_token(scope):
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": TOKEN_NEEDED})  # before accepting: refused
        else:
            await JSONResponse({"detail": TOKEN_NEEDED}, status_code=status.HTTP_401_UNAUTHORIZED, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)

    def _carries_token(self, scope: Scope) -> bool:
        """Exactly one Authorization header, `Bearer <token>`; the scheme in any case (RFC 9110)."""
        values = [value for name, value in scope["headers"] if name == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, credentials = values[0].strip().partition(b" ")
        return scheme.lower() == b"bearer" and hmac.compare_digest(credentials.strip(), self._expected)
