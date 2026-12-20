"""Passwords: how they are stored, checked, generated and judged.

Stored as scrypt hashes (Python's standard library), a memory-hard function: guessing passwords
from a stolen table costs memory as well as time, so specialised hardware gains little. Each hash
carries its own salt and cost, so the cost can be raised later and old hashes still verify.

The cost is one of the scrypt settings OWASP's Password Storage Cheat Sheet lists as equivalent
(N=2^14, r=8, p=5): it trades memory for computation, 16 MB a check rather than 128. At most four checks run at once, so a burst of sign-ins cannot
take more than 64 MB, however many requests the API serves together.
"""

import base64
import hashlib
import hmac
import secrets
import string
import threading

PRODUCTION_COST = (2**14, 8, 5)  # scrypt's N, r and p
COST = PRODUCTION_COST  # what new hashes use (the tests lower it, for speed)
MAX_MEMORY = 2**26  # bytes scrypt may use for one check: room for the cost above
_AT_ONCE = threading.BoundedSemaphore(4)
SALT_BYTES, KEY_BYTES = 16, 32
MIN_LENGTH, MAX_LENGTH = 12, 128
TEMPORARY_LENGTH = 16
# Easy to read aloud or copy: no 0/O, 1/l/I.
_ALPHABET = "".join(c for c in string.ascii_letters + string.digits if c not in "0O1lI")
_COMMON = frozenset({"password1234", "123456789012", "qwertyuiop12", "letmein12345", "welcome12345", "administrator", "passwordpassword", "changeme1234", "verikyb12345"})
# A dummy hash to check against when the account does not exist, so a wrong username takes as
# long as a wrong password and the response time does not tell which names exist.
_DUMMY: str | None = None


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    n, r, p = COST
    key = _scrypt(password, salt, n, r, p, KEY_BYTES)
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(key)}"


def verify_password(password: str, stored: str | None) -> bool:
    """True when the password matches the stored hash. No stored hash, or one this code cannot
    read, never matches; the comparison takes the same time whatever the difference."""
    if not stored:
        _spend_a_check(password)
        return False
    try:
        scheme, n, r, p, salt, key = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(key)
        found = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p), len(expected))
    except ValueError:
        return False
    return hmac.compare_digest(found, expected)


def spend_a_check(password: str) -> None:
    """As long as checking a password, against nothing: for an account that does not exist."""
    _spend_a_check(password)


def temporary_password() -> str:
    """A random password for a new account or a reset: about 92 bits, easy to copy."""
    while True:
        candidate = "".join(secrets.choice(_ALPHABET) for _ in range(TEMPORARY_LENGTH))
        if any(c.isdigit() for c in candidate) and any(c.isupper() for c in candidate) and any(c.islower() for c in candidate):
            return candidate


def password_problem(password: str, *, username: str, email: str) -> str | None:
    """What is wrong with a new password, or None. Length matters most (NIST SP 800-63B): at least
    12 characters, no composition rules, but not the username, the email or a common password."""
    if len(password) < MIN_LENGTH:
        return f"use at least {MIN_LENGTH} characters"
    if len(password) > MAX_LENGTH:
        return f"use at most {MAX_LENGTH} characters"
    if password != password.strip():
        return "do not start or end the password with a space"
    folded = password.casefold()
    if folded in _COMMON or len(set(folded)) < 4:
        return "this password is too common or too repetitive"
    if username.casefold() in folded or email.casefold().partition("@")[0] in folded:
        return "do not put your username or email in the password"
    return None


def _spend_a_check(password: str) -> None:
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _DUMMY)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, length: int) -> bytes:
    with _AT_ONCE:
        return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=length, maxmem=MAX_MEMORY)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()
