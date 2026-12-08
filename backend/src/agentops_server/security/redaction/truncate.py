"""Size cap for already redacted JSON-like values."""

import json
from decimal import Decimal

MARKER = "agentops.truncated"
MAX_FIELD_BYTES = 256 * 1024
COMPACT = (",", ":")
JSONB_SPACING = (", ", ": ")


def _size(value: object, separators: tuple[str, str] = COMPACT) -> int:
    text = json.dumps(value, ensure_ascii=False, separators=separators)
    return len(text.encode("utf-8", "surrogatepass")) + _numeric(value)


def _numeric(value: object) -> int:
    """Bytes jsonb adds to floats: it prints them as numeric in fixed point, 1e-300 in 302."""
    if isinstance(value, float):
        return len(format(Decimal(repr(value)), "f")) - len(repr(value))
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list | tuple):
        return sum(_numeric(v) for v in value)
    return 0


def _longest(value: object) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list | tuple):
        return max((_longest(v) for v in value), default=0)
    return 0


def _cut(value: object, limit: int) -> object:
    if isinstance(value, str):
        if len(value) <= limit:
            return value
        head = value[:limit]
        # A high surrogate without its low half would produce invalid UTF-16 downstream.
        return head[:-1] if head and 0xD800 <= ord(head[-1]) <= 0xDBFF else head
    if isinstance(value, dict):
        return {k: _cut(v, limit) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_cut(v, limit) for v in value]
    return value


def _marked(value: object) -> dict[object, object]:
    if isinstance(value, dict):
        return {**value, MARKER: True}
    return {MARKER: True, "value": value}


def truncate_json(
    value: object, max_bytes: int = MAX_FIELD_BYTES, separators: tuple[str, str] = COMPACT
) -> tuple[object, bool]:
    """Cut long strings until the UTF-8 JSON fits in max_bytes and mark the result.

    Binary search on a single per-string cap keeps this at O(n log n).
    Raises ValueError when max_bytes cannot hold the bare marker object.
    """
    if max_bytes < (floor := _size({MARKER: True}, separators)):
        raise ValueError(f"max_bytes must be at least {floor}")
    if _size(value, separators) <= max_bytes:
        return value, False
    lo, hi = 0, _longest(value)
    if _size(_marked(_cut(value, lo)), separators) > max_bytes:
        return {MARKER: True}, True
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _size(_marked(_cut(value, mid)), separators) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return _marked(_cut(value, lo)), True
