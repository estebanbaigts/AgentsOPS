"""Keyset pagination: opaque cursors over the (created_at, id) order used by list endpoints."""

import base64
import binascii
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import Query
from sqlalchemy import Row

from agentops_server.core.errors import ValidationFailedError

DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 200
MAX_CURSOR_CHARS: Final = 256

Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
Cursor = Annotated[str | None, Query(max_length=MAX_CURSOR_CHARS)]


def encode_cursor(created_at: datetime, row_id: UUID) -> str:
    raw = json.dumps([created_at.isoformat(), str(row_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    invalid = ValidationFailedError("invalid cursor")
    try:
        values: Any = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if not isinstance(values, list) or len(values) != 2:
            raise invalid
        if not all(isinstance(value, str) for value in values):
            raise invalid
        created_at, row_id = datetime.fromisoformat(values[0]), UUID(values[1])
        if created_at.tzinfo is None:
            raise invalid
        # The database stores UTC, so a value that leaves the datetime range there is invalid.
        created_at = created_at.astimezone(UTC)
    except (binascii.Error, ValueError, TypeError, UnicodeError, OverflowError):
        raise invalid from None
    return created_at, row_id


def split_page(
    rows: Sequence[Row[*tuple[Any, ...]]], limit: int, id_key: str = "id"
) -> tuple[list[dict[str, Any]], str | None]:
    """Rows fetched with limit + 1: the first limit rows, and a cursor when more remain."""
    items = [dict(row._mapping) for row in rows[:limit]]
    if len(rows) <= limit:
        return items, None
    last = rows[limit - 1]._mapping
    return items, encode_cursor(last["created_at"], last[id_key])


def page(items: list[dict[str, Any]], next_cursor: str | None, limit: int) -> dict[str, Any]:
    return {"data": items, "meta": {"next_cursor": next_cursor, "limit": limit}}
