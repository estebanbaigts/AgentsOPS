"""Safe conversion of any value to JSON data, then redaction and the per field size cap."""

import dataclasses
import json
import math
import re
from collections.abc import Mapping
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import PurePath
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from agentops import redaction

MAX_DEPTH = 32
# Each node costs at least 2 bytes of JSON, so a payload past this budget is over the cap anyway.
MAX_NODES = 200_000
MAX_FIELD_BYTES = 256 * 1024
MAX_REPR_CHARS = 1000
# str() of an int past 4300 digits raises on Python 3.11 and later.
MAX_INT_BITS = 14_000
PREVIEW_CHARS = 4096
TRUNCATED = "agentops.truncated"
CYCLE = "[agentops:cycle]"
TOO_DEEP = "[agentops:max_depth]"
TOO_MANY = "[agentops:max_nodes]"
UNREPRESENTABLE = "[agentops:unrepresentable]"
COMPACT = (",", ":")
# The server measures metadata and attributes as jsonb prints them.
JSONB_SPACING = (", ", ": ")
SURROGATE = re.compile("[\ud800-\udfff]")


def _repr(value: object, redact: bool) -> str:
    try:
        text = repr(value)
    except Exception:
        return UNREPRESENTABLE
    if len(text) <= MAX_REPR_CHARS:
        return text
    if redact:
        # Before the cut, so a secret cut in half cannot slip past the detectors.
        text = redaction.redact_text(text)
    return text[:MAX_REPR_CHARS] + "..."


def _dict_form(value: object) -> object:
    """Fields of a dataclass, namespace or pydantic like object, so key redaction sees them."""
    if isinstance(value, SimpleNamespace):
        return vars(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name, None) for f in dataclasses.fields(value)}
    dump = getattr(value, "model_dump", None)
    return dump() if callable(dump) else value


def to_json(value: object, redact: bool = False) -> Any:
    """Turn any value into JSON compatible data; never raises, a bad node becomes its repr."""
    nodes = 0

    def walk(value: object, depth: int, path: frozenset[int]) -> Any:
        nonlocal nodes
        nodes += 1
        if nodes > MAX_NODES:
            return TOO_MANY
        try:
            return convert(value, depth, path)
        except Exception:
            return _repr(value, redact)

    def convert(value: object, depth: int, path: frozenset[int]) -> Any:  # noqa: PLR0911, PLR0912
        if value is None or isinstance(value, (bool, str)):
            return value
        if isinstance(value, int):
            return value if value.bit_length() <= MAX_INT_BITS else UNREPRESENTABLE
        if isinstance(value, float):
            number = float(value)
            if math.isnan(number):
                return "NaN"
            return number if math.isfinite(number) else ("Infinity" if number > 0 else "-Infinity")
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        if isinstance(value, (UUID, Decimal, PurePath)):
            return str(value)
        if isinstance(value, (bytes, bytearray, memoryview)):
            return f"[agentops:bytes len={len(value)}]"
        if id(value) in path:
            return CYCLE
        if depth >= MAX_DEPTH:
            return TOO_DEEP
        inner = path | {id(value)}
        if isinstance(value, tuple) and hasattr(value, "_asdict"):
            value = value._asdict()
        if isinstance(value, Mapping):
            out: dict[str, Any] = {}
            for k, v in value.items():
                out[_key(k)] = walk(v, depth + 1, inner)
                if nodes > MAX_NODES:
                    break
            return out
        if isinstance(value, (list, tuple, set, frozenset)):
            items: list[Any] = []
            for v in value:
                items.append(walk(v, depth + 1, inner))
                if nodes > MAX_NODES:
                    break
            return items
        form = _dict_form(value)
        if form is not value:
            return walk(form, depth + 1, inner)
        return _repr(value, redact)

    return walk(value, 0, frozenset())


def _key(key: object) -> str:
    if isinstance(key, str):
        return key
    try:
        return str(key)
    except Exception:
        return UNREPRESENTABLE


def _scrub(value: Any, nul: bool) -> Any:
    """Strict UTF-8 refuses lone surrogates, and jsonb refuses NUL."""
    if isinstance(value, str):
        value = SURROGATE.sub("\ufffd", value)
        return value.replace("\x00", "\ufffd") if nul else value
    if isinstance(value, dict):
        return {_scrub(k, nul): _scrub(v, nul) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, nul) for v in value]
    return value


def _numeric(value: object) -> int:
    """Bytes jsonb adds to floats: it prints them in fixed point, 1e-300 in 302 chars."""
    if isinstance(value, float):
        return len(format(Decimal(repr(value)), "f")) - len(repr(value))
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return sum(_numeric(v) for v in value)
    return 0


def prepare(value: object, redact: bool, jsonb: bool = False) -> Any:
    """Payload pipeline: JSON data, then redaction, then the 256 KiB cap; never raises.

    jsonb is for metadata and attributes: NUL is replaced and the size uses jsonb spacing.
    """
    try:
        data = to_json(value, redact)
        if redact:
            data = redaction.redact(data)
        separators = JSONB_SPACING if jsonb else COMPACT
        text = json.dumps(data, ensure_ascii=False, separators=separators)
        if SURROGATE.search(text) or (jsonb and "\\u0000" in text):
            data = _scrub(data, jsonb)
            text = json.dumps(data, ensure_ascii=False, separators=separators)
        size = len(text.encode("utf-8"))
        if "e-" in text or "e+" in text:
            size += _numeric(data)
        if size <= MAX_FIELD_BYTES:
            return data
        return {TRUNCATED: True, "preview": text[:PREVIEW_CHARS]}
    except Exception:
        return UNREPRESENTABLE


def prepare_text(text: str, redact: bool) -> str:
    """Error messages and stacks stay strings, so they are cut rather than replaced."""
    if redact:
        text = redaction.redact_text(text)
    raw = SURROGATE.sub("\ufffd", text).encode("utf-8")
    if len(raw) <= MAX_FIELD_BYTES:
        return raw.decode("utf-8")
    return raw[:MAX_FIELD_BYTES].decode("utf-8", "ignore")
