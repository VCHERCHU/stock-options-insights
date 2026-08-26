"""Password hashing, session cookies, and the role guard.

Passwords use hashlib.scrypt from the standard library, so there is no argon2 or
bcrypt dependency to install. Sessions are a signed cookie carrying nothing but
the user id - the role is re-read from the database on every request, so
promoting or demoting a user takes effect immediately instead of waiting for
their cookie to expire.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets

from fastapi import HTTPException, Request, status
from itsdangerous import BadSignature, URLSafeSerializer

from . import db

COOKIE_NAME = "soi_session"
SESSION_MAX_AGE = 14 * 24 * 3600  # 14 days

# scrypt parameters. n=2**15 keeps a single hash around 100ms on a laptop, which
# is slow enough to matter to an attacker and fast enough for a login form.
_SCRYPT_N = 2 ** 15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SALT_BYTES = 16

# scrypt needs 128 * n * r * p bytes - 32 MiB at the parameters above - and
# OpenSSL refuses anything over its own 32 MiB default, so it must be raised
# explicitly or every call fails with "memory limit exceeded". Set generously so
# that raising _SCRYPT_N later does not reintroduce the same failure, and so
# that verifying a hash stored under stronger parameters still works.
_SCRYPT_MAXMEM = 192 * 1024 * 1024


class ConfigError(RuntimeError):
    """Raised when required configuration is missing."""


def session_secret() -> str:
    secret = os.environ.get("SESSION_SECRET", "").strip()
    if not secret:
        raise ConfigError(
            "SESSION_SECRET is not set. Copy .env.example to .env and generate one with:\n"
            '  python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )
    return secret


def _serializer() -> URLSafeSerializer:
    return URLSafeSerializer(session_secret(), salt="soi-session")


def hash_password(password: str) -> str:
    """Return 'scrypt$n$r$p$salt_hex$hash_hex'."""
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters")
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P, salt.hex(), digest.hex()
    )


def verify_password(password: str, stored: str) -> bool:
    """Constant-time check of a password against a stored hash."""
    try:
        scheme, n, r, p, salt_hex, hash_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=_SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), hash_hex)


def issue_session(user_id: int) -> str:
    return _serializer().dumps({"uid": int(user_id)})


async def read_session(request: Request):
    """Return the signed-in user row, or None. Role always comes from the DB."""
    raw = request.cookies.get(COOKIE_NAME)
    if not raw:
        return None
    try:
        data = _serializer().loads(raw)
    except BadSignature:
        return None
    uid = data.get("uid")
    if not isinstance(uid, int):
        return None
    return await db.get_user(uid)


async def require_user(request: Request):
    user = await read_session(request)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Sign in to continue."
        )
    return user


def require_role(*roles: str):
    """Dependency factory guarding write routes.

    Used as Depends(require_role("guru")). A Fellow hitting a Guru-only route
    gets 403, not a redirect, so the restriction is testable.
    """

    async def _guard(request: Request):
        user = await require_user(request)
        if user["role"] not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This action is limited to: " + ", ".join(roles),
            )
        return user

    return _guard
