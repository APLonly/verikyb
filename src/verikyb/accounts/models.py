"""What the API says about an account: never its password hash or its lock-out counters."""

import re
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime, StringConstraints

from verikyb.models import DomainModel, Persona

_USERNAME = re.compile(r"^[a-z][a-z0-9._-]{1,63}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _username(value: str) -> str:
    if not _USERNAME.match(value):
        raise ValueError("2 to 64 characters: lower-case letters, digits, '.', '_' or '-', starting with a letter")
    return value


def _email(value: str) -> str:
    if not _EMAIL.match(value):
        raise ValueError("not an email address")
    return value


Username = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=64), AfterValidator(_username)]
Email = Annotated[str, StringConstraints(strip_whitespace=True, max_length=254), AfterValidator(_email)]
FullName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Account(DomainModel):
    username: str
    email: str
    full_name: str
    role: Persona
    active: bool
    is_demo: bool
    must_change_password: bool
    locked: bool  # too many wrong passwords: refused until `locked_until`
    auth_version: int
    created_at: AwareDatetime
    created_by: str
    last_login_at: AwareDatetime | None
    password_expires_at: AwareDatetime | None  # a temporary password's last day


class AccountList(DomainModel):
    accounts: list[Account]
    total: int  # matching the filters, across every page


class NewAccount(DomainModel):
    username: Username
    email: Email
    full_name: FullName
    role: Persona


class AccountChange(DomainModel):
    """An admin's change; a field left out stays as it is."""

    email: Email | None = None
    full_name: FullName | None = None
    role: Persona | None = None
    active: bool | None = None


class SignIn(DomainModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=64)]
    password: Annotated[str, StringConstraints(max_length=256)]


class PasswordChange(DomainModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=64)]
    current_password: Annotated[str, StringConstraints(max_length=256)]
    new_password: Annotated[str, StringConstraints(max_length=256)]


class Issued(DomainModel):
    """A new account or a reset: the account, and whether its email went. The temporary password
    is shown only when no email could carry it (`email_error` says why), and only this once."""

    account: Account
    emailed: bool
    email_error: str | None = None
    temporary_password: str | None = None


def is_locked(locked_until: datetime | None, now: datetime) -> bool:
    return locked_until is not None and locked_until > now
