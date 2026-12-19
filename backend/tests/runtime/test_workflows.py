"""The workflow routes through the HTTP API: versions, roles, tenants, providers, cap and audit."""

import asyncio
from datetime import datetime
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7
from agentops_server.modules.runtime import service
from tests.agents.conftest import api_key, create_agent
from tests.conftest import FakeClock, bearer, new_client, register_user
from tests.runtime.definitions import SHORT_STRIPE, definition, llm
from tests.tenants.conftest import AddMember, Member

API = "/api/v1"
SECRET = "sk-ant-api03-FAKEfakeFAKEfake0123456789"
ITEM_KEYS = {"id", "agent_id", "name", "version", "definition", "created_by", "created_at"}


@pytest.fixture(autouse=True)
def _wipe_identity_rows(admin: AsyncConnection) -> None:
    """Every test here writes users and tenants; the admin fixture truncates them afterwards."""


@pytest.fixture
async def agent_id(client: AsyncClient, owner: Member) -> str:
    return str((await create_agent(client, owner))["id"])


def _path(agent: str) -> str:
    return f"{API}/agents/{agent}/workflows"


async def _post(
    client: AsyncClient, caller: Member, agent: str, name: str = "research", **body: Any
) -> Response:
    payload = {"name": name, "definition": definition(), **body}
    return await client.post(_path(agent), headers=caller.headers, json=payload)


async def _create(client: AsyncClient, caller: Member, agent: str, **body: Any) -> dict[str, Any]:
    response = await _post(client, caller, agent, **body)
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


def _code(response: Response) -> str:
    code: str = response.json()["type"].rsplit("/", 1)[-1]
    return code


async def test_create_and_get(client: AsyncClient, owner: Member, agent_id: str) -> None:
    created = await _create(client, owner, agent_id, name="  research ")
    assert set(created) == ITEM_KEYS
    assert (created["agent_id"], created["name"], created["version"]) == (agent_id, "research", 1)
    assert created["created_by"] == owner.user_id
    assert created["definition"]["deadline_s"] == 120
    assert created["definition"]["steps"][0]["retry"]["max_attempts"] == 1
    response = await client.get(f"{API}/workflows/{created['id']}", headers=owner.headers)
    assert response.status_code == 200
    assert response.json()["data"] == created


async def test_versions(client: AsyncClient, owner: Member, agent_id: str) -> None:
    other_agent = str((await create_agent(client, owner, name="other"))["id"])
    first = await _create(client, owner, agent_id)
    second = await _create(client, owner, agent_id, definition=definition(llm(prompt="v2 $query")))
    renamed = await _create(client, owner, agent_id, name="summary")
    elsewhere = await _create(client, owner, other_agent)
    assert [w["version"] for w in (first, second, renamed, elsewhere)] == [1, 2, 1, 1]
    old = await client.get(f"{API}/workflows/{first['id']}", headers=owner.headers)
    assert old.json()["data"]["definition"]["steps"][0]["prompt_template"] == "Plan for $query"


async def test_concurrent_creates_number_versions(
    app: FastAPI, owner: Member, agent_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks = service._check_definition
    arrived: list[None] = []
    both = asyncio.Event()

    async def rendezvous(*args: Any) -> dict[str, Any]:
        # Both requests reach the version lookup together, so only the lock keeps them apart.
        value = await checks(*args)
        arrived.append(None)
        if len(arrived) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 5)
        return value

    monkeypatch.setattr(service, "_check_definition", rendezvous)
    clients = [new_client(app) for _ in range(2)]
    try:
        responses = await asyncio.gather(*(_post(c, owner, agent_id) for c in clients))
    finally:
        for c in clients:
            await c.aclose()
    assert [r.status_code for r in responses] == [201, 201]
    assert sorted(r.json()["data"]["version"] for r in responses) == [1, 2]


async def test_roles(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    agent_id: str,
) -> None:
    viewer = await add_member("viewer")
    member = await add_member("member")
    assert (await _post(client, viewer, agent_id)).status_code == 403
    created = await _create(client, member, agent_id)
    assert created["created_by"] == member.user_id
    assert (await client.get(_path(agent_id), headers=viewer.headers)).status_code == 200
    one = f"{API}/workflows/{created['id']}"
    assert (await client.get(one, headers=viewer.headers)).status_code == 200

    read_key = await api_key(client, owner, ["read"])
    ingest_key = await api_key(client, owner, ["ingest", "read"])
    body = {"name": "k", "definition": definition()}
    for key in (read_key, ingest_key):
        assert (await client.post(_path(agent_id), headers=key, json=body)).status_code == 403
    assert (await client.get(one, headers=read_key)).status_code == 200
    only_ingest = await api_key(client, owner, ["ingest"])
    assert (await client.get(one, headers=only_ingest)).status_code == 403
    assert (await client.get(_path(agent_id), headers=only_ingest)).status_code == 403


async def test_other_tenant_gets_404(client: AsyncClient, owner: Member, agent_id: str) -> None:
    created = await _create(client, owner, agent_id)
    registered = await register_user(client, email="b@example.com", tenant_name="Beta")
    headers = bearer(registered["access_token"])
    stranger = Member(registered["user_id"], "b@example.com", registered["tenant_id"], headers, "")
    assert (
        await client.get(f"{API}/workflows/{created['id']}", headers=headers)
    ).status_code == 404
    assert (await client.get(_path(agent_id), headers=headers)).status_code == 404
    assert (await _post(client, stranger, agent_id)).status_code == 404
    unknown = str(uuid7())
    assert (await client.get(f"{API}/workflows/{unknown}", headers=headers)).status_code == 404
    assert (await _post(client, owner, unknown)).status_code == 404
    assert (await client.get(_path(unknown), headers=owner.headers)).status_code == 404


async def test_provider_allowlist(client: AsyncClient, owner: Member, agent_id: str) -> None:
    body = definition(llm(), llm("draft", "hi", provider="anthropic"))
    refused = await _post(client, owner, agent_id, definition=body)
    assert refused.status_code == 422
    assert _code(refused) == "provider_not_allowed"
    assert "draft" in refused.json()["detail"]
    allowed = {"allowed_providers": ["mock", "anthropic"]}
    patched = await client.patch(f"{API}/tenant", headers=owner.headers, json=allowed)
    assert patched.status_code == 200, patched.text
    await _create(client, owner, agent_id, definition=body)


@pytest.mark.parametrize(
    "where",
    [
        lambda: definition(llm(prompt=f"Use {SECRET} for $query")),
        lambda: definition(llm(system_template=f"key {SECRET}")),
        lambda: definition(
            {"id": "s", "type": "tool", "tool": "template", "args": {"text": SECRET}}
        ),
    ],
)
async def test_secret_refused_without_echo(
    client: AsyncClient, owner: Member, agent_id: str, admin: AsyncConnection, where: Any
) -> None:
    response = await _post(client, owner, agent_id, definition=where())
    assert response.status_code == 422
    assert _code(response) == "definition_secret"
    assert response.json()["detail"].startswith("steps[0].")
    assert SECRET not in response.text
    count = await admin.scalar(text("SELECT count(*) FROM workflows"))
    await admin.rollback()
    assert count == 0


async def test_invalid_bodies(client: AsyncClient, owner: Member, agent_id: str) -> None:
    for body in (
        {"name": "x", "definition": definition(llm(prompt="$"))},
        {"name": "x", "definition": definition(llm(provider="openai", base_url="http://x"))},
        {"name": "", "definition": definition()},
        {"name": "x" * 101, "definition": definition()},
        {"name": "x"},
        {"name": "x", "definition": definition(), "version": 3},
    ):
        response = await client.post(_path(agent_id), headers=owner.headers, json=body)
        assert response.status_code == 422, body
        assert "http://x" not in response.text
    nested = await _post(client, owner, agent_id, definition=definition(llm(prompt="${nope}")))
    assert nested.json()["errors"][0]["loc"] == ["body", "definition"]
    assert "steps[0].prompt_template" in nested.json()["errors"][0]["msg"]


async def test_tenant_cap(
    client: AsyncClient, owner: Member, agent_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_WORKFLOWS_PER_TENANT", 2)
    await _create(client, owner, agent_id)
    await _create(client, owner, agent_id, name="other")
    refused = await _post(client, owner, agent_id)
    assert refused.status_code == 409
    assert _code(refused) == "workflow_limit"


async def test_audit_row(
    client: AsyncClient, owner: Member, agent_id: str, admin: AsyncConnection
) -> None:
    created = await _create(client, owner, agent_id)
    rows = (
        await admin.execute(
            text(
                "SELECT actor_user_id::text, target_type, target_id, details FROM audit_logs"
                " WHERE action = 'workflow.created'"
            )
        )
    ).all()
    await admin.rollback()
    assert [tuple(row) for row in rows] == [
        (owner.user_id, "workflow", created["id"], {"agent_id": agent_id, "name": "research"})
    ]


async def test_list(client: AsyncClient, owner: Member, agent_id: str) -> None:
    made = [await _create(client, owner, agent_id, name=n) for n in ("a", "b", "a", "a")]
    response = await client.get(_path(agent_id), headers=owner.headers, params={"limit": 3})
    page_one = response.json()
    assert [item["id"] for item in page_one["data"]] == [m["id"] for m in made[::-1][:3]]
    assert all("definition" not in item for item in page_one["data"])
    assert set(page_one["data"][0]) == ITEM_KEYS - {"definition"}
    cursor = page_one["meta"]["next_cursor"]
    rest = await client.get(
        _path(agent_id), headers=owner.headers, params={"limit": 3, "cursor": cursor}
    )
    assert [item["id"] for item in rest.json()["data"]] == [made[0]["id"]]
    assert rest.json()["meta"]["next_cursor"] is None

    named = await client.get(_path(agent_id), headers=owner.headers, params={"name": "a"})
    assert [item["version"] for item in named.json()["data"]] == [3, 2, 1]
    none = await client.get(_path(agent_id), headers=owner.headers, params={"name": "zzz"})
    assert none.json()["data"] == []
    bad = await client.get(_path(agent_id), headers=owner.headers, params={"cursor": "nope"})
    assert bad.status_code == 422


async def test_stored_size_cap(client: AsyncClient, owner: Member, agent_id: str) -> None:
    # Under the raw cap, but jsonb writes 1e-300 out in full and defaults add fields.
    steps = [llm(f"p{n}", "p" * 16000) for n in range(3)]
    steps += [llm(f"t{n}", "hi", temperature=1e-300) for n in range(47)]
    response = await _post(client, owner, agent_id, definition=definition(*steps))
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "definition must be at most 65536 bytes"


async def test_secret_property_name_refused(
    client: AsyncClient, owner: Member, agent_id: str
) -> None:
    stripe = SHORT_STRIPE
    body = definition()
    body["input_schema"]["properties"][stripe] = {"type": "string"}
    response = await _post(client, owner, agent_id, definition=body)
    assert response.status_code == 422, response.text
    assert _code(response) == "definition_secret"
    assert response.json()["detail"] == "input_schema.properties contains a secret"
    assert stripe not in response.text


async def test_list_newest_first_matches_version(
    app: FastAPI,
    client: AsyncClient,
    owner: Member,
    *,
    agent_id: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks = service._check_definition
    delayed = asyncio.Event()

    async def slow_first(*args: Any) -> dict[str, Any]:
        if not delayed.is_set():
            delayed.set()
            await asyncio.sleep(0.5)
        return await checks(*args)

    monkeypatch.setattr(service, "_check_definition", slow_first)
    slow_client = new_client(app)
    try:
        first = asyncio.create_task(_post(slow_client, owner, agent_id))
        await delayed.wait()
        clock.advance(1)
        second = await _post(client, owner, agent_id)
        assert (await first).status_code == second.status_code == 201
    finally:
        await slow_client.aclose()
    listed = (await client.get(_path(agent_id), headers=owner.headers)).json()["data"]
    assert [item["version"] for item in listed] == [2, 1]
    newest, oldest = (datetime.fromisoformat(item["created_at"]) for item in listed)
    assert newest > oldest


async def test_secret_key_in_json_text_refused(
    client: AsyncClient, owner: Member, agent_id: str
) -> None:
    stripe = SHORT_STRIPE
    body = definition(llm(prompt=f'{{"{stripe}": 1}}'))
    response = await _post(client, owner, agent_id, definition=body)
    assert response.status_code == 422, response.text
    assert _code(response) == "definition_secret"
    assert response.json()["detail"] == "steps[0].prompt_template contains a secret"
    assert stripe not in response.text


async def test_tenant_denied_keys_apply(client: AsyncClient, owner: Member, agent_id: str) -> None:
    redaction = {"redaction_config": {"denied_keys": ["internal_ref"]}}
    patched = await client.patch(f"{API}/tenant", headers=owner.headers, json=redaction)
    assert patched.status_code == 200, patched.text
    body = definition(llm(prompt='{"internal_ref": "abc"}'))
    response = await _post(client, owner, agent_id, definition=body)
    assert response.status_code == 422, response.text
    assert _code(response) == "definition_secret"
    assert "abc" not in response.text


async def test_openai_compat_name_uses_openai_allowlist(
    app: FastAPI, client: AsyncClient, owner: Member, agent_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    compat = app.state.settings.model_copy(update={"openai_compat_system": "azure.openai"})
    monkeypatch.setattr(app.state, "settings", compat)
    body = definition(llm(provider="azure.openai"))
    refused = await _post(client, owner, agent_id, definition=body)
    assert refused.status_code == 422
    assert _code(refused) == "provider_not_allowed"
    allowed = {"allowed_providers": ["openai"]}
    patched = await client.patch(f"{API}/tenant", headers=owner.headers, json=allowed)
    assert patched.status_code == 200, patched.text
    await _create(client, owner, agent_id, definition=body)
