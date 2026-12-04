"""API keys of the form aok_<prefix>_<secret>, stored as a peppered HMAC."""

import hashlib
import hmac
import re
import secrets
import string
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

SCHEME: Final = "aok"
PREFIX_LENGTH: Final = 8
SECRET_BYTES: Final = 32
MIN_PEPPER_BYTES: Final = 32
KEY_LENGTH: Final = len(SCHEME) + 1 + PREFIX_LENGTH + 1 + SECRET_BYTES * 2
_PREFIX_ALPHABET: Final = string.ascii_lowercase + string.digits
_PREFIX_RE: Final = re.compile(r"[a-z0-9]{8}")
_SECRET_RE: Final = re.compile(r"[0-9a-f]{64}")


class InvalidApiKeyError(ValueError):
    """The raw value is not a well formed API key."""


@dataclass(frozen=True, slots=True)
class GeneratedApiKey:
    full_key: str = field(repr=False)
    prefix: str
    secret_hash: bytes
    pepper_version: int


@dataclass(frozen=True, slots=True)
class VerifyResult:
    valid: bool
    needs_rehash: bool


def hash_secret(pepper: bytes, prefix: str, secret: str) -> bytes:
    if len(pepper) < MIN_PEPPER_BYTES:
        raise ValueError("API key pepper must be at least 32 bytes")
    return hmac.new(pepper, prefix.encode() + b":" + secret.encode(), hashlib.sha256).digest()


def generate_api_key(peppers: Mapping[int, bytes], current_version: int) -> GeneratedApiKey:
    pepper = peppers.get(current_version)
    if pepper is None:
        raise ValueError("current API key pepper version is not configured")
    prefix = "".join(secrets.choice(_PREFIX_ALPHABET) for _ in range(PREFIX_LENGTH))
    secret = secrets.token_hex(SECRET_BYTES)
    return GeneratedApiKey(
        full_key=f"{SCHEME}_{prefix}_{secret}",
        prefix=prefix,
        secret_hash=hash_secret(pepper, prefix, secret),
        pepper_version=current_version,
    )


def parse_api_key(raw: str) -> tuple[str, str]:
    if len(raw) != KEY_LENGTH:
        raise InvalidApiKeyError("malformed API key")
    parts = raw.split("_", 2)
    if (
        len(parts) != 3
        or parts[0] != SCHEME
        or not _PREFIX_RE.fullmatch(parts[1])
        or not _SECRET_RE.fullmatch(parts[2])
    ):
        raise InvalidApiKeyError("malformed API key")
    return parts[1], parts[2]


def verify_api_key(
    raw: str,
    stored_prefix: str,
    stored_hash: bytes,
    stored_version: int,
    peppers: Mapping[int, bytes],
) -> VerifyResult:
    invalid = VerifyResult(valid=False, needs_rehash=False)
    try:
        prefix, secret = parse_api_key(raw)
    except InvalidApiKeyError:
        return invalid
    pepper = peppers.get(stored_version)
    if pepper is None or prefix != stored_prefix:
        return invalid
    if not hmac.compare_digest(hash_secret(pepper, prefix, secret), stored_hash):
        return invalid
    return VerifyResult(valid=True, needs_rehash=stored_version != max(peppers))
