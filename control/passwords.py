"""Web sign-in passwords. They are mu-dsh's own, not Unix passwords: each is
kept as a salted scrypt hash in users.json, which only root can read, and
checked by the root daemon when the gateway asks (see controlserver.py)."""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import secrets

# scrypt cost: about 50 ms and 32 MiB per hash.
N, R, P = 2**15, 8, 1
MIN_LENGTH = 8  # for passwords users choose on the web
MAX_LENGTH = 1024


class PasswordError(Exception):
    pass


def check(password: str) -> None:
    """What every password must be: something the control socket can carry."""
    if not password:
        raise PasswordError("password must not be empty")
    if "\n" in password or "\0" in password or len(password) > MAX_LENGTH:
        raise PasswordError(f"password must be one line of at most {MAX_LENGTH} characters")


def check_new(user: str, password: str) -> str | None:
    """The rules for a password a user picks on the web; returns the complaint, or None.
    Passwords an administrator sets get only check()."""
    try:
        check(password)
    except PasswordError as e:
        return str(e).capitalize() + "."
    if len(password) < MIN_LENGTH:
        return f"The password must have at least {MIN_LENGTH} characters."
    if password.lower() == user.lower():
        return "The password must not be your user name."
    return None


def hash_password(password: str, n: int = N) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt${n}${R}${P}${_b64(salt)}${_b64(_scrypt(password, salt, n, R, P))}"


def verify(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, key = stored.split("$")
        if scheme != "scrypt":
            return False
        return hmac.compare_digest(_scrypt(password, _unb64(salt), int(n), int(r), int(p)), _unb64(key))
    except ValueError:
        return False


def verify_nothing(password: str) -> None:
    """Spend what verify() spends, so refusing an unknown user takes as long as a wrong password."""
    verify(password, _dummy())


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024, dklen=32)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _unb64(text: str) -> bytes:
    return base64.b64decode(text, validate=True)


@functools.cache
def _dummy() -> str:
    return hash_password(secrets.token_urlsafe(16))
