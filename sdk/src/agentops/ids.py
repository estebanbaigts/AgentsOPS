"""Trace and span identifiers and wire timestamps."""

import secrets
from datetime import datetime, timedelta, timezone


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    """UTC ISO 8601 with milliseconds and a Z suffix, as the ingest contract shows."""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")[:-6] + "Z"


def before(moment: datetime, milliseconds: float) -> datetime:
    return moment - timedelta(milliseconds=milliseconds)
