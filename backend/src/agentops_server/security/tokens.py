"""HS256 access tokens and hashed opaque tokens for refresh and invitation flows."""

import hashlib
import secrets
import time
from dataclasses import dataclass
from typing import Final
from uuid import UUID

import jwt

ALGORITHM: Final = "HS256"
MIN_SECRET_BYTES: Final = 32
DEFAULT_ACCESS_TTL_SECONDS: Final = 900
_REQUIRED_CLAIMS: Final = ("sub", "tid", "tv", "jti", "iat", "exp")
_GENERIC_MESSAGE: Final = "invalid access token"


class InvalidTokenError(Exception):
    """The access token is missing, malformed, expired or not signed by us."""


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    sub: UUID
    tid: UUID
    tv: int
    jti: str
    iat: int
    exp: int


def _check_secret(secret: bytes) -> None:
    if len(secret) < MIN_SECRET_BYTES:
        raise ValueError("JWT secret must be at least 32 bytes")


def issue_access_token(  # noqa: PLR0917
    secret: bytes,
    sub: UUID,
    tid: UUID,
    tv: int,
    ttl_seconds: int = DEFAULT_ACCESS_TTL_SECONDS,
    now: int | None = None,
) -> str:
    _check_secret(secret)
    iat = int(time.time()) if now is None else now
    payload = {
        "sub": str(sub),
        "tid": str(tid),
        "tv": tv,
        "jti": secrets.token_urlsafe(16),
        "iat": iat,
        "exp": iat + ttl_seconds,
    }
    return jwt.encode(payload, secret, algorithm=ALGORITHM)


def _uuid_claim(value: object) -> UUID:
    if not isinstance(value, str):
        raise InvalidTokenError(_GENERIC_MESSAGE)
    try:
        parsed = UUID(value)
    except ValueError:
        raise InvalidTokenError(_GENERIC_MESSAGE) from None
    # Only the canonical form we issue is accepted.
    if str(parsed) != value:
        raise InvalidTokenError(_GENERIC_MESSAGE)
    return parsed


def _int_claim(value: object) -> int:
    # bool is an int subclass and must not pass as a number.
    if type(value) is not int:
        raise InvalidTokenError(_GENERIC_MESSAGE)
    return value


def decode_access_token(secret: bytes, token: str, now: int | None = None) -> AccessTokenClaims:
    _check_secret(secret)
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            # Time checks happen below so callers can inject the clock.
            options={"require": list(_REQUIRED_CLAIMS), "verify_exp": False, "verify_iat": False},
        )
    except jwt.PyJWTError:
        raise InvalidTokenError(_GENERIC_MESSAGE) from None
    jti = payload["jti"]
    if not isinstance(jti, str) or not jti:
        raise InvalidTokenError(_GENERIC_MESSAGE)
    claims = AccessTokenClaims(
        sub=_uuid_claim(payload["sub"]),
        tid=_uuid_claim(payload["tid"]),
        tv=_int_claim(payload["tv"]),
        jti=jti,
        iat=_int_claim(payload["iat"]),
        exp=_int_claim(payload["exp"]),
    )
    current = int(time.time()) if now is None else now
    if claims.exp <= current:
        raise InvalidTokenError(_GENERIC_MESSAGE)
    return claims


def new_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def hash_opaque_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()
