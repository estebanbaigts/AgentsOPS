"""Classification of mapping keys that name sensitive values."""

import re
from collections.abc import Iterable

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SEPARATORS = re.compile(r"[_\-. ]+")

BUILTIN_DENIED: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "api_key",
    "apikey",
    "auth",
    "authorization",
    "cookie",
    "set_cookie",
    "session",
    "private_key",
    "client_secret",
    "iban",
    "card_number",
    "cvv",
    "ssn",
    "passport",
)

# A denied word followed only by one of these names a metric about the secret, not the secret.
_BENIGN_SUFFIXES = frozenset({"count", "type", "usage"})


def segments(key: str) -> tuple[str, ...]:
    """Split a key into lowercase words: apiKey, api-key and API_KEY all give (api, key)."""
    return tuple(s for s in _SEPARATORS.split(_CAMEL.sub("_", key).lower()) if s)


def normalise(key: str) -> str:
    return "_".join(segments(key))


def denylist(extra: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    """Built-in and tenant entries as segment tuples."""
    entries = {segments(e) for e in (*BUILTIN_DENIED, *extra)} - {()}
    return tuple(sorted(entries, key=lambda e: (-len(e), e)))


def is_protected(norm: str) -> bool:
    """Token usage metrics must survive even when a tenant denies a matching word."""
    return norm.startswith("gen_ai_usage") or norm.endswith("_tokens") or norm == "max_tokens"


def classify(key: str, denied: tuple[tuple[str, ...], ...], allowed: frozenset[str]) -> str | None:
    """Return the matched denylist class for a sensitive key, or None."""
    segs = segments(key)
    norm = "_".join(segs)
    if is_protected(norm) or norm in allowed:
        return None
    hits = [
        (len(entry), i, entry)
        for entry in denied
        for i in range(len(segs) - len(entry) + 1)
        if segs[i : i + len(entry)] == entry and not _benign(segs[i + len(entry) :])
    ]
    # Longest entry wins, then the one nearest the end: authToken is a token, not an auth.
    return "_".join(max(hits)[2]) if hits else None


def _benign(rest: tuple[str, ...]) -> bool:
    return len(rest) == 1 and rest[0] in _BENIGN_SUFFIXES
