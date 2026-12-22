"""Accounts and their rules, on the test database: passwords stored only as hashes, sign-in with
lock-out, temporary passwords that must be changed and expire, and the admin's changes, which never
leave the console without an active admin."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, select, text, update
from sqlalchemy.exc import DBAPIError

from verikyb import cli
from verikyb.accounts import passwords
from verikyb.accounts import store as account_store
from verikyb.accounts.models import AccountChange, NewAccount
from verikyb.accounts.passwords import hash_password, password_problem, temporary_password, verify_password
from verikyb.accounts.store import LOCKOUT, MAX_FAILED_LOGINS, AccountError, AccountNotFoundError, AccountStore, SignInRefusedError
from verikyb.db.schema import users
from verikyb.models import Persona

NEW_PASSWORD = "a phrase nobody else would pick"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(db_engine: Engine, clock: Clock) -> AccountStore:
    return AccountStore(db_engine, now=clock)


def _new(username: str = "asha", role: Persona = Persona.ANALYST, email: str | None = None) -> NewAccount:
    return NewAccount(username=username, email=email or f"{username}@example.com", full_name=username.title(), role=role)


def _remove(store: AccountStore, username: str, action: str, *, by: str) -> None:
    """Takes an account's access away: deactivates, demotes or deletes it."""
    if action == "delete":
        store.delete(username, by=by)
    else:
        store.change(username, AccountChange(active=False) if action == "deactivate" else AccountChange(role=Persona.ANALYST), by=by)


def _signed_up(store: AccountStore, username: str = "asha", role: Persona = Persona.ANALYST) -> None:
    """An account that has chosen its own password, NEW_PASSWORD."""
    issued = store.create(_new(username, role), by="admin-1")
    store.change_password(username, issued.temporary_password, NEW_PASSWORD)


# Passwords


def test_a_password_is_stored_only_as_a_salted_hash() -> None:
    first, second = hash_password("correct horse battery"), hash_password("correct horse battery")

    assert first != second  # each has its own salt
    assert "correct horse" not in first
    assert first.startswith("scrypt$")
    assert verify_password("correct horse battery", first)
    assert not verify_password("correct horse batterY", first)


def test_production_hashes_at_owasps_cost_within_bounded_memory() -> None:
    n, r, p = passwords.PRODUCTION_COST
    assert (n, r, p) == (2**14, 8, 5)
    assert 128 * r * n <= passwords.MAX_MEMORY  # scrypt's memory for one check fits its allowance
    assert (n, r, p) in {(2**17, 8, 1), (2**16, 8, 2), (2**15, 8, 3), (2**14, 8, 5), (2**13, 8, 10)}  # OWASP's equivalent settings


@pytest.mark.parametrize("stored", [None, "", "md5$abc", "scrypt$not$a$valid$hash$here", "nonsense"])
def test_a_missing_or_unreadable_hash_never_matches(stored: str | None) -> None:
    assert not verify_password("anything at all", stored)


def test_a_temporary_password_is_long_mixed_and_never_the_same() -> None:
    passwords = {temporary_password() for _ in range(50)}

    assert len(passwords) == 50
    assert all(len(p) == 16 and any(c.isdigit() for c in p) and any(c.isupper() for c in p) and any(c.islower() for c in p) for p in passwords)
    assert not any(c in p for p in passwords for c in "0O1lI")  # nothing easily misread


@pytest.mark.parametrize(
    ("password", "problem"),
    [
        ("short phrase", None),
        ("too short", "use at least 12 characters"),
        ("x" * 129, "use at most 128 characters"),
        (" leading space here", "do not start or end the password with a space"),
        ("aaaaaaaaaaaaaa", "this password is too common or too repetitive"),
        ("Password1234", "this password is too common or too repetitive"),
        ("my name is asha, ok", "do not put your username or email in the password"),
    ],
)
def test_a_new_password_is_judged_by_length_and_what_it_gives_away(password: str, problem: str | None) -> None:
    assert password_problem(password, username="asha", email="asha.rao@example.com") == problem


# Creating accounts


def test_a_new_account_has_a_temporary_password_that_must_be_changed_and_expires(store: AccountStore, clock: Clock, db_engine: Engine) -> None:
    issued = store.create(_new(), by="admin-1")

    account = issued.account
    assert (account.username, account.role, account.active, account.must_change_password) == ("asha", Persona.ANALYST, True, True)
    assert account.password_expires_at == clock.now + timedelta(days=7)
    with db_engine.connect() as connection:
        stored = connection.execute(select(users.c.password_hash).where(users.c.username == "asha")).scalar_one()
    assert issued.temporary_password not in stored
    assert verify_password(issued.temporary_password, stored)
    assert [e["action"] for e in store.events("asha")] == ["account_created"]


@pytest.mark.parametrize(
    ("first", "second", "message"),
    [
        (_new("asha"), _new("ASHA", email="other@example.com"), "the username asha is taken"),
        (_new("asha"), _new("ravi", email="ASHA@example.com"), "another account already uses ASHA@example.com"),
    ],
)
def test_a_username_or_email_is_taken_whatever_its_case(store: AccountStore, first: NewAccount, second: NewAccount, message: str) -> None:
    store.create(first, by="admin-1")

    with pytest.raises(AccountError, match=message):
        store.create(second, by="admin-1")


def test_a_deleted_accounts_name_stays_taken_but_its_email_is_free(store: AccountStore) -> None:
    store.create(_new("asha"), by="admin-1")
    store.delete("asha", by="admin-1")

    with pytest.raises(AccountError, match="taken"):
        store.create(_new("asha", email="new@example.com"), by="admin-1")
    store.create(_new("ravi", email="asha@example.com"), by="admin-1")  # the email may be used again


@pytest.mark.parametrize("username", ["a", "1asha", "asha rao", "asha@home", "x" * 65, ""])
def test_a_username_must_be_a_plain_name(username: str) -> None:
    with pytest.raises(ValidationError):
        _new(username)


# Signing in


def test_the_right_password_signs_in_and_is_recorded(store: AccountStore, clock: Clock) -> None:
    _signed_up(store)

    account = store.sign_in("  ASHA ", NEW_PASSWORD)

    assert account.username == "asha"
    assert account.last_login_at == clock.now
    assert store.events("asha")[-1]["action"] == "signed_in"


@pytest.mark.parametrize("username", ["nobody", "asha"])
def test_a_wrong_name_and_a_wrong_password_get_the_same_answer(store: AccountStore, username: str) -> None:
    _signed_up(store)

    with pytest.raises(SignInRefusedError, match=r"^the username or password is wrong$"):
        store.sign_in(username, "a wrong password, sadly")


def test_five_wrong_passwords_lock_the_account_for_fifteen_minutes(store: AccountStore, clock: Clock) -> None:
    _signed_up(store)
    for _ in range(MAX_FAILED_LOGINS):
        with pytest.raises(SignInRefusedError, match="wrong"):
            store.sign_in("asha", "a wrong password, sadly")

    with pytest.raises(SignInRefusedError, match="too many wrong passwords"):
        store.sign_in("asha", NEW_PASSWORD)  # locked: even the right one
    assert store.get("asha").locked

    clock.now += LOCKOUT
    assert store.sign_in("asha", NEW_PASSWORD).username == "asha"
    assert not store.get("asha").locked


def test_a_right_password_clears_the_count_of_wrong_ones(store: AccountStore) -> None:
    _signed_up(store)
    for _ in range(MAX_FAILED_LOGINS - 1):
        with pytest.raises(SignInRefusedError):
            store.sign_in("asha", "a wrong password, sadly")
    store.sign_in("asha", NEW_PASSWORD)

    with pytest.raises(SignInRefusedError, match="wrong"):  # counting starts again: not locked
        store.sign_in("asha", "a wrong password, sadly")


def test_a_deactivated_or_deleted_account_cannot_sign_in(store: AccountStore) -> None:
    _signed_up(store, "asha")
    _signed_up(store, "ravi")
    store.change("asha", AccountChange(active=False), by="admin-1")
    store.delete("ravi", by="admin-1")

    for username in ("asha", "ravi"):
        with pytest.raises(SignInRefusedError, match=r"^the username or password is wrong$"):
            store.sign_in(username, NEW_PASSWORD)


def test_a_temporary_password_stops_working_after_seven_days(store: AccountStore, clock: Clock) -> None:
    issued = store.create(_new(), by="admin-1")
    clock.now += timedelta(days=7)

    with pytest.raises(SignInRefusedError, match="temporary password has expired"):
        store.sign_in("asha", issued.temporary_password)


def test_a_demo_account_has_no_password_to_sign_in_with(store: AccountStore) -> None:
    with pytest.raises(SignInRefusedError):
        store.sign_in("analyst-1", "")


# Changing one's password


def test_changing_the_password_ends_other_sessions_and_clears_the_temporary_flag(store: AccountStore) -> None:
    issued = store.create(_new(), by="admin-1")
    before = store.get("asha").auth_version

    account = store.change_password("asha", issued.temporary_password, NEW_PASSWORD)

    assert (account.must_change_password, account.password_expires_at) == (False, None)
    assert account.auth_version == before + 1
    with pytest.raises(SignInRefusedError):
        store.sign_in("asha", issued.temporary_password)


@pytest.mark.parametrize(("new", "message"), [("short", "at least 12"), ("TEMPORARY", "different from the current one")])
def test_a_new_password_that_breaks_the_rules_is_refused(store: AccountStore, new: str, message: str) -> None:
    issued = store.create(_new(), by="admin-1")

    with pytest.raises(AccountError, match=message):
        store.change_password("asha", issued.temporary_password, issued.temporary_password if new == "TEMPORARY" else new)
    assert store.get("asha").must_change_password


def test_the_wrong_current_password_counts_towards_the_lock(store: AccountStore) -> None:
    _signed_up(store)
    for _ in range(MAX_FAILED_LOGINS):
        with pytest.raises(SignInRefusedError):
            store.change_password("asha", "not my password, no", "a brand new long phrase")

    assert store.get("asha").locked


# The admin's changes


def test_a_reset_issues_a_new_temporary_password_lifts_the_lock_and_ends_sessions(store: AccountStore) -> None:
    _signed_up(store)
    for _ in range(MAX_FAILED_LOGINS):
        with pytest.raises(SignInRefusedError):
            store.sign_in("asha", "a wrong password, sadly")
    version = store.get("asha").auth_version

    issued = store.reset_password("asha", by="admin-1")

    assert (issued.account.locked, issued.account.must_change_password) == (False, True)
    assert issued.account.auth_version == version + 1
    assert store.sign_in("asha", issued.temporary_password).username == "asha"
    with pytest.raises(SignInRefusedError):
        store.sign_in("asha", NEW_PASSWORD)


def test_a_new_role_or_deactivation_ends_the_session_but_a_new_name_does_not(store: AccountStore) -> None:
    store.create(_new(), by="admin-1")
    version = store.get("asha").auth_version

    assert store.change("asha", AccountChange(full_name="Asha Rao"), by="admin-1").auth_version == version
    assert store.change("asha", AccountChange(role=Persona.REVIEWER), by="admin-1").auth_version == version + 1
    assert store.change("asha", AccountChange(active=False), by="admin-1").auth_version == version + 2
    assert [e["details"] for e in store.events("asha")[1:]] == [{"full_name": "Asha Rao"}, {"role": "reviewer"}, {"active": "False"}]


@pytest.mark.parametrize("action", ["deactivate", "demote", "delete"])
def test_nobody_can_remove_their_own_access(store: AccountStore, action: str) -> None:
    _signed_up(store, "boss", Persona.ADMIN)

    with pytest.raises(AccountError, match="your own"):
        _remove(store, "boss", action, by="boss")


@pytest.mark.parametrize("action", ["deactivate", "demote", "delete"])
def test_the_last_active_admin_cannot_be_taken_away(store: AccountStore, action: str) -> None:
    _signed_up(store, "boss", Persona.ADMIN)
    store.change("admin-1", AccountChange(active=False), by="boss")  # the demo admin out of the way

    with pytest.raises(AccountError, match="last active admin"):
        _remove(store, "boss", action, by="someone-else")
    assert store.get("boss").active


def test_two_admins_removing_each_other_at_once_leave_one(store: AccountStore) -> None:
    _signed_up(store, "ada", Persona.ADMIN)
    _signed_up(store, "bea", Persona.ADMIN)
    store.change("admin-1", AccountChange(active=False), by="system")  # the demo admin out of the way

    def remove(pair: tuple[str, str]) -> str:
        target, by = pair
        try:
            store.change(target, AccountChange(active=False), by=by)
        except AccountError as error:
            return str(error)
        return "done"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(remove, [("ada", "bea"), ("bea", "ada")]))

    assert outcomes == ["done", "this is the last active admin: make another admin first"]
    assert sum(store.get(name).active for name in ("ada", "bea")) == 1


def test_an_account_that_does_not_exist_is_said_to_be_missing(store: AccountStore) -> None:
    with pytest.raises(AccountNotFoundError):
        store.change("nobody", AccountChange(active=False), by="admin-1")


def test_the_search_filters_and_pages_and_hides_deleted_accounts(store: AccountStore) -> None:
    for number in range(12):
        store.create(_new(f"user{number:02d}", Persona.REVIEWER if number % 3 == 0 else Persona.ANALYST), by="admin-1")
    store.delete("user01", by="admin-1")

    page = store.search(q="USER", offset=0, limit=5)
    reviewers = store.search(role=Persona.REVIEWER, q="user")

    assert page.total == 11
    assert [a.username for a in page.accounts] == ["user00", "user02", "user03", "user04", "user05"]
    assert [a.username for a in reviewers.accounts] == ["user00", "user03", "user06", "user09"]
    assert store.search(active=False).total == 0  # deleted is not "deactivated"


def test_an_account_is_not_looked_up_again_for_a_while_and_a_change_made_here_is_seen_at_once(store: AccountStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The API asks who is calling at every call: with the database far away, that was most of the wait."""
    _signed_up(store)
    looked_up: list[str] = []
    real = AccountStore._row
    monkeypatch.setattr(AccountStore, "_row", lambda self, username: looked_up.append(username) or real(self, username))

    found = [store.find(name) for name in ("asha", "Asha ", "ASHA")]
    asked = len(looked_up)
    nobody = [store.find("nobody"), store.find("nobody")]
    asked_for_nobody = len(looked_up) - asked
    store.change("asha", AccountChange(role=Persona.REVIEWER), by="admin-1")
    changed = store.find("asha")
    store.delete("asha", by="admin-1")

    assert {account.username for account in found if account} == {"asha"}
    assert (asked, asked_for_nobody) == (1, 1)
    assert nobody == [None, None]
    assert changed is not None
    assert changed.role is Persona.REVIEWER
    assert store.find("asha") is None


def test_every_store_in_a_process_sees_what_another_changed(store: AccountStore, db_engine: Engine) -> None:
    _signed_up(store)
    other = AccountStore(db_engine)
    before = other.find("asha")

    store.change("asha", AccountChange(active=False), by="admin-1")
    after = other.find("asha")

    assert before is not None
    assert after is not None
    assert (before.active, after.active) == (True, False)


def test_a_change_made_by_another_process_is_seen_once_what_is_known_is_old(store: AccountStore, db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    _signed_up(store)
    store.find("asha")
    with db_engine.begin() as connection:  # the command line, say
        connection.execute(update(users).where(users.c.username == "asha").values(active=False))

    kept = store.find("asha")
    monkeypatch.setattr(account_store, "KNOWN_SECONDS", -1.0)  # time passes
    seen = store.find("asha")

    assert kept is not None
    assert seen is not None
    assert (kept.active, seen.active) == (True, False)


def test_account_events_cannot_be_rewritten(store: AccountStore, db_engine: Engine) -> None:
    store.create(_new(), by="admin-1")

    with pytest.raises(DBAPIError, match="append-only"), db_engine.begin() as connection:
        connection.execute(text("UPDATE account_events SET actor = 'nobody'"))


def test_demo_accounts_are_made_once_and_removed_for_production(store: AccountStore) -> None:
    store.ensure_demo_users()  # already there: nothing doubles

    assert sum(a.is_demo for a in store.search(limit=100).accounts) == 5
    assert store.remove_demo_users() == 5
    assert store.search(limit=100).total == 0


# The first admin, from the command line


def test_the_command_line_creates_an_admin_with_a_password_shown_once(store: AccountStore, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["users", "create-admin", "--username", "Boss", "--email", "boss@example.com", "--name", "The Boss"]) == 0

    printed = capsys.readouterr().out
    password = printed.split("temporary password (shown once): ")[1].split()[0]
    account = store.sign_in("boss", password)
    assert (account.role, account.must_change_password, account.created_by) == (Persona.ADMIN, True, "cli")


@pytest.mark.parametrize(("arguments", "message"), [(["--username", "admin-1", "--email", "x@example.com"], "taken"), (["--username", "1bad", "--email", "x@example.com"], "username")])
def test_the_command_line_refuses_an_admin_it_cannot_create(arguments: list[str], message: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["users", "create-admin", *arguments, "--name", "Someone"]) == 1
    assert message in capsys.readouterr().err
