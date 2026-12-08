"""Payload pipeline through the API: redaction, truncation, encryption at rest, fail closed."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.security.redaction import MARKER, MAX_FIELD_BYTES
from tests.conftest import new_client
from tests.executions.conftest import (
    EXECUTIONS,
    INGEST,
    SECRET,
    get,
    ingest,
    span,
    span_id,
    spans_by_id,
    start,
    stored_blobs,
    trace_id,
)
from tests.tenants.conftest import Member

REDACTED = "[REDACTED:anthropic]"


@pytest.fixture
async def lenient(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Returns 500 responses instead of raising the server's exception."""
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://testserver") as ac:
        yield ac


async def _plaintext_columns(admin: AsyncConnection) -> str:
    rows = (
        await admin.execute(
            text(
                "SELECT metadata::text FROM executions UNION ALL SELECT attributes::text FROM spans"
                " UNION ALL SELECT details::text FROM audit_logs"
            )
        )
    ).scalars()
    joined = " ".join(rows)
    await admin.rollback()
    return joined


async def test_planted_secret_is_redacted_everywhere(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    secret = f"key {SECRET} end"
    created = await start(
        client,
        ingest_key,
        input={"prompt": secret, "api_key": "plain"},
        metadata={"env": "dev", "note": secret},
    )
    trace, sid = created["trace_id"], span_id()
    item = span(
        trace,
        sid,
        input=[secret],
        output=secret,
        attributes={"tool": secret, "password": "hunter2"},
        error={"type": "E", "message": secret, "stack": f"line 1\n{secret}"},
        status="error",
    )
    completion = {
        "type": "completion",
        "trace_id": trace,
        "status": "FAILED",
        "output": {"answer": secret},
        "error": {"type": "Boom", "message": secret},
    }
    assert await ingest(client, ingest_key, [item, completion]) == {"accepted": 2, "rejected": []}

    blobs = await stored_blobs(admin)
    assert len(blobs) > 0
    assert SECRET.encode() not in blobs
    assert b"hunter2" not in blobs
    plaintext = await _plaintext_columns(admin)
    assert SECRET not in plaintext
    assert "hunter2" not in plaintext

    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    redacted = f"key {REDACTED} end"
    assert detail["input"] == {"prompt": redacted, "api_key": "[REDACTED:api_key]"}
    assert detail["metadata"] == {"env": "dev", "note": redacted}
    assert (detail["output"], detail["error_message"]) == ({"answer": redacted}, redacted)
    stored = (await spans_by_id(client, owner.headers, created["id"]))[sid]
    assert (stored["input"], stored["output"]) == ([redacted], redacted)
    assert (stored["error_message"], stored["stack_trace"]) == (redacted, f"line 1\n{redacted}")
    assert stored["attributes"] == {
        "tool": redacted,
        "password": "[REDACTED:password]",
        "agentops.redactions": {"anthropic": 5, "password": 1},
    }
    assert SECRET not in json.dumps(
        (await get(client, owner.headers, f"{created['id']}/trace")).json()
    )


async def test_tenant_redaction_settings_apply(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    settings = {"redaction_config": {"denied_keys": ["customer"], "redact_emails": True}}
    assert (
        await client.patch("/api/v1/tenant", headers=owner.headers, json=settings)
    ).status_code == 200
    created = await start(
        client, ingest_key, input={"customer": "acme", "mail": "a@example.com"}, metadata={}
    )
    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    assert detail["input"] == {"customer": "[REDACTED:customer]", "mail": "[REDACTED:email]"}


async def test_oversize_payloads_are_truncated_after_redaction(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    # The secret straddles the cut, so truncating first would keep its prefix.
    straddling = "a" * (MAX_FIELD_BYTES - 20) + SECRET + "b" * 100
    created = await start(client, ingest_key, input=straddling, metadata={"big": "x" * 300_000})
    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    assert detail["input"][MARKER] is True
    assert "sk-ant" not in detail["input"]["value"]
    assert len(json.dumps(detail["input"], separators=(",", ":"))) <= MAX_FIELD_BYTES
    assert detail["metadata"][MARKER] is True
    assert len(detail["metadata"]["big"]) < 300_000

    sid = span_id()
    item = span(created["trace_id"], sid, attributes={"big": "y" * 300_000}, output="z" * 300_000)
    assert (await ingest(client, ingest_key, [item]))["accepted"] == 1
    stored = (await spans_by_id(client, owner.headers, created["id"]))[sid]
    assert stored["attributes"][MARKER] is True
    assert stored["output"][MARKER] is True


@pytest.mark.parametrize(
    ("raw", "field"),
    [
        (b'{"agent_name": "a", "input": NaN}', "input"),
        (b'{"agent_name": "a", "input": {"x": Infinity}}', "input"),
        (b'{"agent_name": "a", "input": "\\ud800"}', "input"),
        (b'{"agent_name": "a", "metadata": {"k": "a\\u0000b"}}', "metadata"),
        (b'{"agent_name": "a", "metadata": {"a\\u0000": 1}}', "metadata"),
        (b'{"agent_name": "a", "metadata": {"k": NaN}}', "metadata"),
    ],
)
async def test_invalid_json_values_are_422(
    client: AsyncClient, owner: Member, raw: bytes, field: str, admin: AsyncConnection
) -> None:
    response = await client.post(
        EXECUTIONS, headers={**owner.headers, "Content-Type": "application/json"}, content=raw
    )
    assert response.status_code == 422, (field, response.text)
    count = await admin.scalar(text("SELECT count(*) FROM executions"))
    await admin.rollback()
    assert count == 0


async def test_nul_in_encrypted_payloads_is_kept(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key, input="a\x00b")
    assert (await get(client, owner.headers, created["id"])).json()["data"]["input"] == "a\x00b"
    raw = json.dumps(
        {
            "items": [
                span(created["trace_id"], span_id(), attributes={"k": "a\x00"}, input=float("nan"))
            ]
        }
    )
    response = await client.post(
        INGEST, headers={**ingest_key, "Content-Type": "application/json"}, content=raw
    )
    assert response.json()["rejected"][0]["code"] == "validation"


async def test_tampered_ciphertext_fails_closed(
    lenient: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    created = await start(lenient, ingest_key, input={"q": "private words"})
    await admin.execute(
        text(
            "UPDATE executions SET input_enc = set_byte(input_enc, 30, get_byte(input_enc, 30) # 1)"
        )
    )
    await admin.commit()
    response = await get(lenient, owner.headers, created["id"])
    assert response.status_code == 500
    assert response.json()["title"] == "Internal server error"
    assert "private" not in response.text
    assert "decrypt" not in response.text


async def test_ciphertext_swapped_between_rows_fails_closed(
    lenient: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    first = await start(lenient, ingest_key, input="first secret words")
    second = await start(lenient, ingest_key, input="second")
    sids = [span_id(), span_id()]
    items = [span(first["trace_id"], sid, input=f"span {sid}") for sid in sids]
    assert (await ingest(lenient, ingest_key, items))["accepted"] == 2
    await admin.execute(
        text(
            "UPDATE executions SET input_enc = (SELECT input_enc FROM executions WHERE id = :a)"
            " WHERE id = :b"
        ),
        {"a": first["id"], "b": second["id"]},
    )
    await admin.execute(
        text("UPDATE spans SET output_enc = input_enc WHERE span_id = :s"), {"s": sids[0]}
    )
    await admin.commit()
    assert (await get(lenient, owner.headers, first["id"])).status_code == 200
    swapped = await get(lenient, owner.headers, second["id"])
    assert swapped.status_code == 500
    assert "first secret" not in swapped.text
    assert (await get(lenient, owner.headers, f"{first['id']}/events")).status_code == 500
    # The tree carries no payloads, so it never decrypts.
    assert (await get(lenient, owner.headers, f"{first['id']}/trace")).status_code == 200


async def test_first_writes_create_one_data_key(
    app: FastAPI, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    clients = [new_client(app) for _ in range(8)]
    try:
        responses = await asyncio.gather(
            *(
                c.post(
                    EXECUTIONS,
                    headers=ingest_key,
                    json={"agent_name": "a", "trace_id": trace_id(), "input": i},
                )
                if i % 2
                else c.post(
                    INGEST,
                    headers=ingest_key,
                    json={
                        "items": [
                            {
                                "type": "execution",
                                "agent_name": "a",
                                "trace_id": trace_id(),
                                "input": i,
                            }
                        ]
                    },
                )
                for i, c in enumerate(clients)
            )
        )
        assert {r.status_code for r in responses} == {200, 201}
        keys = await admin.scalar(text("SELECT count(*) FROM tenant_data_keys"))
        await admin.rollback()
        assert keys == 1
        listed = (await clients[0].get(EXECUTIONS, headers=owner.headers)).json()["data"]
        assert len(listed) == 8
        inputs = set()
        for item in listed:
            detail = await clients[0].get(f"{EXECUTIONS}/{item['id']}", headers=owner.headers)
            inputs.add(detail.json()["data"]["input"])
        assert inputs == set(range(8))
    finally:
        for c in clients:
            await c.aclose()


async def test_data_key_is_created_lazily(
    client: AsyncClient, owner: Member, admin: AsyncConnection
) -> None:
    for path in (EXECUTIONS, f"{EXECUTIONS}/{trace_id()[:8]}"):
        await client.get(path, headers=owner.headers)
    count = await admin.scalar(text("SELECT count(*) FROM tenant_data_keys"))
    await admin.rollback()
    assert count == 0
    await start(client, owner.headers)
    count = await admin.scalar(text("SELECT count(*) FROM tenant_data_keys"))
    await admin.rollback()
    assert count == 1


async def test_secrets_in_object_keys_are_rejected(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    objects = [{SECRET: "x"}, {"nested": {SECRET: 1}}, {"s": json.dumps({SECRET: 1})}]
    for metadata in objects:
        body = {"trace_id": trace_id(), "agent_name": "a", "metadata": metadata}
        response = await client.post(EXECUTIONS, headers=ingest_key, json=body)
        assert response.status_code == 422, metadata
        assert SECRET not in response.text
    created = await start(client, ingest_key)
    items = [span(created["trace_id"], span_id(), attributes=value) for value in objects]
    result = await ingest(client, ingest_key, items)
    assert [r["code"] for r in result["rejected"]] == ["validation"] * 3
    assert SECRET not in await _plaintext_columns(admin)


async def test_secrets_in_names_and_error_types_are_rejected(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    for field in ("name", "agent_name"):
        body: dict[str, Any] = {"trace_id": trace_id(), "agent_name": "a", field: SECRET}
        response = await client.post(EXECUTIONS, headers=ingest_key, json=body)
        assert response.status_code == 422, field
    created = await start(client, ingest_key)
    trace = created["trace_id"]
    error = {"type": SECRET, "message": "m"}
    items: list[Any] = [
        span(trace, span_id(), name=SECRET),
        span(trace, span_id(), error=error),
        {"type": "completion", "trace_id": trace, "status": "FAILED", "error": error},
    ]
    result = await ingest(client, ingest_key, items)
    assert [r["code"] for r in result["rejected"]] == ["validation"] * 3
    path = f"{EXECUTIONS}/{created['id']}/complete"
    completion: dict[str, Any] = {"status": "FAILED", "error": error}
    assert (await client.post(path, headers=ingest_key, json=completion)).status_code == 422
    columns = await admin.execute(
        text(
            "SELECT coalesce(name, '') || coalesce(error_type, '') FROM executions"
            " UNION ALL SELECT name || coalesce(error_type, '') FROM spans"
            " UNION ALL SELECT name FROM agents UNION ALL SELECT details::text FROM audit_logs"
        )
    )
    stored = " ".join(columns.scalars())
    await admin.rollback()
    assert SECRET not in stored


async def test_literal_backslash_u0000_is_not_nul(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    metadata = {"pattern": "\\u0000", "k\\u0000": "\\\\u0000"}
    created = await start(client, ingest_key, metadata=metadata)
    sid = span_id()
    item = span(created["trace_id"], sid, attributes=metadata)
    assert (await ingest(client, ingest_key, [item]))["accepted"] == 1
    assert (await spans_by_id(client, owner.headers, created["id"]))[sid]["attributes"] == metadata
    listed = await client.get(
        EXECUTIONS, headers=owner.headers, params={"metadata": json.dumps(metadata)}
    )
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["data"]] == [created["id"]]


async def test_secrets_in_keys_of_json_text_are_rejected(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    wrapped = json.dumps({SECRET: 1})
    # JSON text held in a key of JSON text, so only decoding keys finds the secret.
    nested = json.dumps({wrapped: 1})
    bodies: list[dict[str, Any]] = [
        {"name": wrapped},
        {"name": nested},
        {"agent_name": nested},
        {"agent_name": wrapped},
        {"metadata": {wrapped: "v"}},
        {"metadata": {"k": {json.dumps({"inner": wrapped}): 1}}},
    ]
    for fields in bodies:
        body = {"trace_id": trace_id(), "agent_name": "a", **fields}
        response = await client.post(EXECUTIONS, headers=ingest_key, json=body)
        assert response.status_code == 422, fields
    created = await start(client, ingest_key)
    trace = created["trace_id"]
    error = {"type": wrapped, "message": "m"}
    items: list[Any] = [
        span(trace, span_id(), name=wrapped),
        span(trace, span_id(), name=nested),
        span(trace, span_id(), error={"type": nested, "message": "m"}),
        span(trace, span_id(), attributes={wrapped: 1}),
        span(trace, span_id(), error=error),
        {"type": "completion", "trace_id": trace, "status": "FAILED", "error": error},
    ]
    result = await ingest(client, ingest_key, items)
    assert [r["code"] for r in result["rejected"]] == ["validation"] * 6
    columns = await admin.execute(
        text(
            "SELECT coalesce(name, '') || coalesce(error_type, '') || metadata::text"
            " FROM executions UNION ALL SELECT name || coalesce(error_type, '')"
            " || attributes::text FROM spans UNION ALL SELECT name FROM agents"
            " UNION ALL SELECT details::text FROM audit_logs"
        )
    )
    stored = " ".join(columns.scalars())
    await admin.rollback()
    assert SECRET not in stored


async def test_unknown_keys_are_not_echoed_in_errors(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    response = await client.post(
        EXECUTIONS, headers=ingest_key, json={"agent_name": "a", SECRET: 1}
    )
    assert response.status_code == 422
    created = await start(client, ingest_key)
    completion = {"status": "FAILED", "error": {"type": "E", SECRET: 1}}
    path = f"{EXECUTIONS}/{created['id']}"
    completed = await client.post(f"{path}/complete", headers=ingest_key, json=completion)
    assert completed.status_code == 422
    result = await ingest(
        client, ingest_key, [span(created["trace_id"], span_id(), usage={SECRET: 1})]
    )
    events = await client.post(
        f"{path}/events", headers=ingest_key, json={"items": [{**span(None, span_id()), SECRET: 1}]}
    )
    assert events.json()["rejected"][0]["code"] == "validation"
    for text_ in (response.text, completed.text, json.dumps(result), events.text):
        assert SECRET not in text_
