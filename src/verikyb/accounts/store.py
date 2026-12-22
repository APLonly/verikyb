"""Accounts in Postgres, and the rules about them.

Signing in: five wrong passwords in a row lock the account for 15 minutes; a username that does
not exist costs as long to refuse as a wrong password, and gets the same answer, so neither the
answer nor its time tells which names exist. A deactivated or deleted account, or a temporary
password past its date, cannot sign in.

Admins' changes: each is recorded in `account_events`. The last active admin cannot be
deactivated, demoted or deleted, and nobody can do that to their own account, so the console is
never left without someone to run it. A deleted account keeps its row and its name, which stays
taken: the audit trail names it.
"""

import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Connection, Engine, Row, and_, func, insert, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.exc import IntegrityError

from verikyb.accounts.models import Account, AccountChange, AccountList, NewAccount, is_locked
from verikyb.accounts.passwords import hash_password, password_problem, spend_a_check, temporary_password, verify_password
from verikyb.db.engine import at_once
from verikyb.db.schema import account_events, users
from verikyb.models import Persona

MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=15)
TEMPORARY_PASSWORD_LIFETIME = timedelta(days=7)
DEMO_USERS = (("analyst-1", Persona.ANALYST), ("analyst-2", Persona.ANALYST), ("reviewer-1", Persona.REVIEWER), ("reviewer-2", Persona.REVIEWER), ("admin-1", Persona.ADMIN))
SYSTEM = "system"
WRONG_CREDENTIALS = "the username or password is wrong"


class AccountError(Exception):
    """A request the account rules refuse; the message says why, for the person who asked."""


class AccountNotFoundError(AccountError):
    """No account has this username (or it was deleted)."""


class SignInRefusedError(AccountError):
    """The sign-in failed. The message is safe to show: it never says whether the name exists."""


@dataclass(frozen=True)
class IssuedPassword:
    account: Account
    temporary_password: str


_KNOWN: dict[str, dict[str, tuple[float, Account | None]]] = {}  # database -> username -> (when, the account), for every store on it
KNOWN_SECONDS = 30.0


class AccountStore:
    def __init__(self, engine: Engine, now: Any = None) -> None:
        self._engine = engine
        self._known = _KNOWN.setdefault(str(engine.url), {})
        self._now = now or (lambda: datetime.now(UTC))

    # Reading

    def get(self, username: str) -> Account:
        row = self._row(username)
        if row is None:
            raise AccountNotFoundError(f"no account named {username}")
        return self._account(row)

    def find(self, username: str) -> Account | None:
        """The account, or None. The API asks at every call it gets, several to a page, so what it
        learned is kept for `KNOWN_SECONDS`, unless this process changes an account first: a change
        made by another process (the command line) takes up to that long to be seen."""
        key = username.strip().lower()
        known = self._known.get(key)
        if known is None or time.monotonic() - known[0] > KNOWN_SECONDS:
            row = self._row(username)
            known = self._known[key] = (time.monotonic(), self._account(row) if row is not None else None)
        return known[1]

    def search(self, *, q: str | None = None, role: Persona | None = None, active: bool | None = None, offset: int = 0, limit: int = 50) -> AccountList:
        """Accounts matching the filters, by username; the search matches the username, the name or
        the email, in any case."""
        conditions: list[ColumnElement[bool]] = [users.c.deleted_at.is_(None)]
        if q:
            pattern = f"%{q.strip().lower()}%"
            conditions.append(or_(func.lower(users.c.username).like(pattern), func.lower(users.c.full_name).like(pattern), func.lower(users.c.email).like(pattern)))
        if role is not None:
            conditions.append(users.c.role == role)
        if active is not None:
            conditions.append(users.c.active == active)
        where = and_(*conditions)
        with at_once(self._engine) as connection:
            rows = connection.execute(select(users, func.count().over().label("total")).where(where).order_by(func.lower(users.c.username)).offset(offset).limit(limit)).all()
            total = rows[0].total if rows else connection.execute(select(func.count()).select_from(users).where(where)).scalar_one() if offset else 0
        return AccountList(accounts=[self._account(row) for row in rows], total=total)

    def events(self, username: str) -> list[dict[str, Any]]:
        """What was done to an account, oldest first."""
        with at_once(self._engine) as connection:
            rows = connection.execute(select(account_events).where(account_events.c.username == username.lower()).order_by(account_events.c.seq)).mappings().all()
        return [dict(row) for row in rows]

    # Signing in

    def sign_in(self, username: str, password: str) -> Account:
        """The account, if this is its password and it may sign in now; SignInRefusedError if not."""
        now = self._now()
        row = self._row(username)
        if row is None or not row.active:
            spend_a_check(password)
            self._event(SYSTEM, "sign_in_refused", username, {"reason": "unknown" if row is None else "deactivated"})
            raise SignInRefusedError(WRONG_CREDENTIALS)
        if is_locked(row.locked_until, now):
            spend_a_check(password)
            self._event(SYSTEM, "sign_in_refused", row.username, {"reason": "locked"})
            raise SignInRefusedError(f"too many wrong passwords: try again after {row.locked_until:%H:%M} UTC, or ask an admin to reset the password")
        if not verify_password(password, row.password_hash):
            failed = row.failed_logins + 1
            locked_until = now + LOCKOUT if failed >= MAX_FAILED_LOGINS else None
            self._set(row.username, failed_logins=0 if locked_until else failed, locked_until=locked_until)
            self._event(SYSTEM, "sign_in_refused", row.username, {"reason": "wrong password", "locked": locked_until is not None})
            raise SignInRefusedError(WRONG_CREDENTIALS)
        if row.must_change_password and row.password_expires_at is not None and row.password_expires_at <= now:
            self._event(SYSTEM, "sign_in_refused", row.username, {"reason": "temporary password expired"})
            raise SignInRefusedError("this temporary password has expired: ask an admin for a new one")
        self._set(row.username, failed_logins=0, locked_until=None, last_login_at=now)
        self._event(row.username, "signed_in", row.username, {})
        return self.get(row.username)

    def change_password(self, username: str, current: str, new: str) -> Account:
        """A user's own change: the current password (a temporary one included), then the new one,
        which must pass the rules and differ from the current. Every other session ends."""
        account = self.sign_in(username, current)  # the same checks, lock-out included
        if new == current:
            raise AccountError("choose a password different from the current one")
        if problem := password_problem(new, username=account.username, email=account.email):
            raise AccountError(problem)
        now = self._now()
        with self._writing() as connection:
            connection.execute(update(users).where(users.c.username == account.username).values(password_hash=hash_password(new), must_change_password=False, password_expires_at=None, password_changed_at=now, auth_version=users.c.auth_version + 1))
        self._event(account.username, "password_changed", account.username, {})
        return self.get(account.username)

    # An admin's changes

    def create(self, new: NewAccount, *, by: str) -> IssuedPassword:
        """A new, active account with a temporary password it must change at its first sign-in."""
        password = temporary_password()
        now = self._now()
        try:
            with self._writing() as connection:
                connection.execute(
                    insert(users).values(
                        username=new.username,
                        email=new.email,
                        full_name=new.full_name,
                        role=new.role,
                        active=True,
                        password_hash=hash_password(password),
                        must_change_password=True,
                        password_expires_at=now + TEMPORARY_PASSWORD_LIFETIME,
                        created_at=now,
                        created_by=by,
                    )
                )
        except IntegrityError as error:
            if "users_username" in str(error.orig):
                raise AccountError(f"the username {new.username} is taken (by a current or a deleted account)") from error
            if "users_email" in str(error.orig):
                raise AccountError(f"another account already uses {new.email}") from error
            raise
        self._event(by, "account_created", new.username, {"role": new.role, "email": new.email})
        return IssuedPassword(self.get(new.username), password)

    def reset_password(self, username: str, *, by: str) -> IssuedPassword:
        """A new temporary password: the old one stops working, sessions end, a lock is lifted."""
        account = self.get(username)
        password = temporary_password()
        self._set(account.username, password_hash=hash_password(password), must_change_password=True, password_expires_at=self._now() + TEMPORARY_PASSWORD_LIFETIME, failed_logins=0, locked_until=None, auth_version=users.c.auth_version + 1)
        self._event(by, "password_reset", account.username, {})
        return IssuedPassword(self.get(account.username), password)

    def change(self, username: str, change: AccountChange, *, by: str) -> Account:
        account = self.get(username)
        values = change.model_dump(exclude_none=True)
        if not values:
            return account
        demoting = values.get("role", account.role) != Persona.ADMIN and account.role is Persona.ADMIN
        deactivating = values.get("active", account.active) is False and account.active
        if (demoting or deactivating) and account.username == by:
            raise AccountError("you cannot deactivate your own account or take away your own admin role")
        if values.get("role", account.role) != account.role or deactivating:
            values["auth_version"] = users.c.auth_version + 1  # a new role or no access: the session ends
        try:
            with self._writing() as connection:
                if demoting or deactivating:
                    self._keep_an_admin(connection, account)
                connection.execute(update(users).where(users.c.username == account.username).values(**values))
        except IntegrityError as error:
            raise AccountError(f"another account already uses {change.email}") from error
        changed = {name: str(value) for name, value in change.model_dump(exclude_none=True).items() if getattr(account, name) != value}
        self._event(by, "account_changed", account.username, changed)
        return self.get(account.username)

    def delete(self, username: str, *, by: str) -> None:
        """Removes the account from sign-in and the lists; its row and name stay for the audit trail."""
        account = self.get(username)
        if account.username == by:
            raise AccountError("you cannot delete your own account")
        with self._writing() as connection:
            self._keep_an_admin(connection, account)
            connection.execute(update(users).where(users.c.username == account.username).values(deleted_at=self._now(), active=False, auth_version=users.c.auth_version + 1))
        self._event(by, "account_deleted", account.username, {"email": account.email})

    # Demo users and the first admin

    def ensure_demo_users(self) -> None:
        """The five demo accounts, for development: no password (they sign in from the demo buttons
        only), and marked as demo so production never has them."""
        now = self._now()
        rows = [{"username": name, "email": f"{name}@demo.invalid", "full_name": name, "role": role, "active": True, "is_demo": True, "must_change_password": False, "created_at": now, "created_by": SYSTEM} for name, role in DEMO_USERS]
        with self._writing() as connection:
            connection.execute(postgres_insert(users).values(rows).on_conflict_do_nothing(index_elements=[text("lower(username)")]))

    def remove_demo_users(self) -> int:
        """Deletes every demo account (production never keeps them); returns how many there were."""
        with self._writing() as connection:
            removed = connection.execute(update(users).where(users.c.is_demo, users.c.deleted_at.is_(None)).values(deleted_at=self._now(), active=False, auth_version=users.c.auth_version + 1)).rowcount
        return int(removed)

    # Helpers

    @contextmanager
    def _writing(self, connected: Callable[[Engine], AbstractContextManager[Connection]] = Engine.begin) -> Iterator[Connection]:
        """A change to the accounts: what is known of them is forgotten once it is made."""
        try:
            with connected(self._engine) as connection:
                yield connection
        finally:
            self._known.clear()

    def _row(self, username: str) -> Row[Any] | None:
        with at_once(self._engine) as connection:
            return connection.execute(select(users).where(func.lower(users.c.username) == username.strip().lower(), users.c.deleted_at.is_(None))).first()

    def _set(self, username: str, **values: Any) -> None:
        with self._writing(at_once) as connection:
            connection.execute(update(users).where(users.c.username == username).values(**values))

    def _keep_an_admin(self, connection: Connection, account: Account) -> None:
        """Refuses to take away the last active admin. The lock makes two admins removing each other
        at the same moment wait in turn, so the second sees the first's change."""
        if account.role is not Persona.ADMIN or not account.active:
            return
        connection.execute(text(f"LOCK TABLE {users.name} IN SHARE ROW EXCLUSIVE MODE"))
        admins = connection.execute(select(func.count()).select_from(users).where(users.c.role == Persona.ADMIN, users.c.active, users.c.deleted_at.is_(None))).scalar_one()
        if admins <= 1:
            raise AccountError("this is the last active admin: make another admin first")

    def _event(self, actor: str, action: str, username: str, details: dict[str, Any]) -> None:
        with at_once(self._engine) as connection:
            connection.execute(insert(account_events).values(at=self._now(), actor=actor, action=action, username=username.strip().lower()[:64], details=details))

    def _account(self, row: Row[Any]) -> Account:
        return Account(
            username=row.username,
            email=row.email,
            full_name=row.full_name,
            role=Persona(row.role),
            active=row.active,
            is_demo=row.is_demo,
            must_change_password=row.must_change_password,
            locked=is_locked(row.locked_until, self._now()),
            auth_version=row.auth_version,
            created_at=row.created_at,
            created_by=row.created_by,
            last_login_at=row.last_login_at,
            password_expires_at=row.password_expires_at if row.must_change_password else None,
        )
