"""The /agents endpoints through the HTTP API: CRUD, filters, pagination, roles and audit."""

import asyncio
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7
from tests.agents.conftest import AGENTS, agent_audit, api_key, create_agent, with_stats
from tests.conftest import FakeClock
from tests.tenants.conftest import AddMember, Member

ITEM_KEYS = {
    "id",
    "name",
    "description",
    "source",
    "provider",
    "model",
    "status",
    "config",
    "created_at",
    "updated_at",
}


def _at(clock: FakeClock) -> str:
    return clock.now.isoformat().replace("+00:00", "Z")


async def _names(client: AsyncClient, caller: Member, **params: Any) -> list[str]:
    response = await client.get(AGENTS, headers=caller.headers, params=params)
    assert response.status_code == 200, response.text
    return [item["name"] for item in response.json()["data"]]


async def test_create_and_get(
    client: AsyncClient, owner: Member, clock: FakeClock, admin: AsyncConnection
) -> None:
    created = await create_agent(
        client,
        owner,
        name="  Support bot ",
        description="Answers\ttickets.\nSecond line.",
        provider=" OpenAI ",
        model="gpt-4o-mini",
        config={"temperature": 0.2, "tools": ["search"], "limits": {"max_tokens": 512}},
    )
    assert set(created) == ITEM_KEYS
    assert created["name"] == "Support bot"
    assert created["description"] == "Answers\ttickets.\nSecond line."
    assert (created["source"], created["status"]) == ("ui", "active")
    assert (created["provider"], created["model"]) == ("openai", "gpt-4o-mini")
    assert created["created_at"] == created["updated_at"] == _at(clock)

    response = await client.get(f"{AGENTS}/{created['id']}", headers=owner.headers)
    assert response.status_code == 200
    assert response.json()["data"] == with_stats(created)
    assert await agent_audit(admin) == [("agent.created", created["id"], {"name": "Support bot"})]


async def test_create_defaults(client: AsyncClient, owner: Member) -> None:
    created = await create_agent(client, owner, name="bare")
    assert (created["description"], created["provider"], created["model"]) == (None, None, None)
    assert created["config"] == {}
    explicit = await create_agent(client, owner, name="nulls", description=None, provider=None)
    assert (explicit["description"], explicit["provider"]) == (None, None)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 101},
        {"name": "bad\x00name"},
        {"name": "a", "status": "inactive"},
        {"name": "a", "source": "sdk"},
        {"name": "a", "unknown": 1},
        {"name": "a", "config": None},
        {"name": "a", "model": ""},
        {"name": "a", "model": "m" * 129},
        {"name": "a", "model": "gpt\x07"},
    ],
)
async def test_create_rejects_invalid_bodies(
    client: AsyncClient, owner: Member, body: dict[str, Any]
) -> None:
    response = await client.post(AGENTS, headers=owner.headers, json=body)
    assert response.status_code == 422, response.text
    assert await _names(client, owner) == []


@pytest.mark.parametrize(
    "description", ["a\x00b", "esc\x1b[31m", "c1\x85", "rtl\u202eoverride", "sep\u2028line"]
)
async def test_description_rejects_control_characters(
    client: AsyncClient, owner: Member, description: str
) -> None:
    response = await client.post(
        AGENTS, headers=owner.headers, json={"name": "a", "description": description}
    )
    assert response.status_code == 422
    assert description not in response.text


async def test_description_length(client: AsyncClient, owner: Member) -> None:
    await create_agent(client, owner, name="long", description="d" * 2000)
    response = await client.post(
        AGENTS, headers=owner.headers, json={"name": "longer", "description": "d" * 2001}
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        ("openai", "openai"),
        (" Anthropic ", "anthropic"),
        ("Azure.OpenAI", "azure.openai"),
        ("mock", "mock"),
        ("aws_bedrock-2", "aws_bedrock-2"),
        ("p" * 64, "p" * 64),
    ],
)
async def test_provider_is_normalised(
    client: AsyncClient, owner: Member, given: str, stored: str
) -> None:
    assert (await create_agent(client, owner, provider=given))["provider"] == stored


@pytest.mark.parametrize(
    "provider", ["", "  ", "-openai", ".x", "open ai", "openai/v1", "p" * 65, "caf\u00e9", 3]
)
async def test_provider_is_rejected(client: AsyncClient, owner: Member, provider: object) -> None:
    response = await client.post(
        AGENTS, headers=owner.headers, json={"name": "a", "provider": provider}
    )
    assert response.status_code == 422


async def test_provider_is_not_checked_against_allowed_providers(
    client: AsyncClient, owner: Member
) -> None:
    # The tenant allows only mock: agents still describe what they call.
    assert (await create_agent(client, owner, provider="openai"))["provider"] == "openai"


async def test_roles_and_api_keys(
    client: AsyncClient, owner: Member, add_member: AddMember
) -> None:
    member = await add_member("member")
    viewer = await add_member("viewer")
    agent = await create_agent(client, member, name="by member")
    path = f"{AGENTS}/{agent['id']}"
    read_key = await api_key(client, owner, ["read"])
    ingest_key = await api_key(client, owner, ["ingest"])

    for headers in (viewer.headers, read_key):
        assert (await client.get(AGENTS, headers=headers)).json()["data"][0]["id"] == agent["id"]
        assert (await client.get(path, headers=headers)).status_code == 200
        mutations = [
            await client.post(AGENTS, headers=headers, json={"name": "nope"}),
            await client.patch(path, headers=headers, json={"name": "nope"}),
            await client.post(f"{path}/activate", headers=headers),
            await client.post(f"{path}/deactivate", headers=headers),
        ]
        assert [r.status_code for r in mutations] == [403] * 4
    for response in (
        await client.get(AGENTS, headers=ingest_key),
        await client.get(path, headers=ingest_key),
        await client.post(AGENTS, headers=ingest_key, json={"name": "nope"}),
    ):
        assert response.status_code == 403
    assert (await client.get(AGENTS)).status_code == 401
    assert await _names(client, owner) == ["by member"]
    assert (await client.get(path, headers=owner.headers)).json()["data"] == with_stats(agent)


async def test_missing_agent_is_404(client: AsyncClient, owner: Member) -> None:
    path = f"{AGENTS}/{uuid7()}"
    for response in (
        await client.get(path, headers=owner.headers),
        await client.patch(path, headers=owner.headers, json={"name": "x"}),
        await client.patch(path, headers=owner.headers, json={}),
        await client.post(f"{path}/activate", headers=owner.headers),
        await client.post(f"{path}/deactivate", headers=owner.headers),
    ):
        assert response.status_code == 404
    assert (await client.get(f"{AGENTS}/not-a-uuid", headers=owner.headers)).status_code == 422


async def test_list_filters(
    client: AsyncClient, owner: Member, clock: FakeClock, admin: AsyncConnection
) -> None:
    for name, provider in (("alpha", "openai"), ("beta", "anthropic"), ("gamma", None)):
        clock.advance(1)
        agent = await create_agent(client, owner, name=name, provider=provider)
    await client.post(f"{AGENTS}/{agent['id']}/deactivate", headers=owner.headers)
    await admin.execute(text("UPDATE agents SET source = 'sdk' WHERE name = 'beta'"))
    await admin.commit()

    assert await _names(client, owner) == ["gamma", "beta", "alpha"]
    assert await _names(client, owner, status="inactive") == ["gamma"]
    assert await _names(client, owner, status="active") == ["beta", "alpha"]
    assert await _names(client, owner, provider="openai") == ["alpha"]
    assert await _names(client, owner, provider=" Anthropic ") == ["beta"]
    assert await _names(client, owner, source="sdk") == ["beta"]
    assert await _names(client, owner, source="ui") == ["gamma", "alpha"]
    assert await _names(client, owner, q="al") == ["alpha"]
    assert await _names(client, owner, q="Al") == []
    assert await _names(client, owner, q="a") == ["alpha"]
    assert await _names(client, owner, source="ui", status="active", provider="openai") == ["alpha"]
    assert await _names(client, owner, source="sdk", provider="openai") == []
    for params in (
        {"status": "paused"},
        {"source": "api"},
        {"provider": "-bad"},
        {"q": ""},
        {"q": "x" * 101},
        {"q": "a\x00"},
        {"limit": 0},
        {"limit": 201},
    ):
        response = await client.get(AGENTS, headers=owner.headers, params=params)
        assert response.status_code == 422, params


async def test_q_matches_a_literal_prefix(client: AsyncClient, owner: Member) -> None:
    for name in ("50% off", "50 percent", "a_b", "acb", "x/y", "xy", "x\\z", "xz"):
        await create_agent(client, owner, name=name)
    assert await _names(client, owner, q="50%") == ["50% off"]
    assert await _names(client, owner, q="a_") == ["a_b"]
    assert await _names(client, owner, q="x/") == ["x/y"]
    assert await _names(client, owner, q="x\\") == ["x\\z"]
    assert await _names(client, owner, q="%") == []
    assert await _names(client, owner, q="_") == []


async def test_pagination(client: AsyncClient, owner: Member, clock: FakeClock) -> None:
    for index in range(5):
        await create_agent(client, owner, name=f"agent {index}")
    # The first five share a created_at, so the id breaks their tie.
    clock.advance(1)
    await create_agent(client, owner, name="agent 5")

    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        response = await client.get(AGENTS, headers=owner.headers, params=params)
        assert response.status_code == 200
        body = response.json()
        assert body["meta"]["limit"] == 2
        seen += [item["name"] for item in body["data"]]
        cursor = body["meta"]["next_cursor"]
        if cursor is None:
            break
    # The id tie break keeps pages consistent with the full listing, without gaps or repeats.
    assert seen == await _names(client, owner)
    assert seen[0] == "agent 5"
    assert sorted(seen) == [f"agent {index}" for index in range(6)]

    for bad in ("not-a-cursor", "W10=", "x" * 257):
        response = await client.get(AGENTS, headers=owner.headers, params={"cursor": bad})
        assert response.status_code == 422


async def test_name_conflicts(client: AsyncClient, owner: Member, admin: AsyncConnection) -> None:
    taken = await create_agent(client, owner, name="dup")
    other = await create_agent(client, owner, name="other")
    for response in (
        await client.post(AGENTS, headers=owner.headers, json={"name": "dup"}),
        await client.post(AGENTS, headers=owner.headers, json={"name": "  dup  "}),
        await client.patch(f"{AGENTS}/{other['id']}", headers=owner.headers, json={"name": "dup"}),
    ):
        assert response.status_code == 409
        assert response.json()["type"].endswith("/agent_name_taken")
    # Names are case sensitive, and keeping your own name is not a conflict.
    await create_agent(client, owner, name="DUP")
    same = await client.patch(
        f"{AGENTS}/{taken['id']}", headers=owner.headers, json={"name": "dup"}
    )
    assert same.status_code == 200
    assert [action for action, _, _ in await agent_audit(admin)] == ["agent.created"] * 3


async def test_concurrent_creates_of_one_name(
    client: AsyncClient, owner: Member, admin: AsyncConnection
) -> None:
    responses = await asyncio.gather(
        *(client.post(AGENTS, headers=owner.headers, json={"name": "race"}) for _ in range(2))
    )
    assert sorted(r.status_code for r in responses) == [201, 409]
    assert await _names(client, owner) == ["race"]
    assert len(await agent_audit(admin)) == 1


async def test_patch_semantics(
    client: AsyncClient, owner: Member, clock: FakeClock, admin: AsyncConnection
) -> None:
    agent = await create_agent(
        client,
        owner,
        name="before",
        description="desc",
        provider="openai",
        model="gpt-4o",
        config={"a": 1},
    )
    path = f"{AGENTS}/{agent['id']}"
    clock.advance(60)
    response = await client.patch(
        path,
        headers=owner.headers,
        json={"name": "after", "description": None, "provider": None, "model": None},
    )
    assert response.status_code == 200
    patched = response.json()["data"]
    assert (patched["name"], patched["description"], patched["provider"], patched["model"]) == (
        "after",
        None,
        None,
        None,
    )
    assert patched["config"] == {"a": 1}
    assert patched["updated_at"] == _at(clock)
    assert patched["created_at"] == agent["created_at"]

    clock.advance(60)
    response = await client.patch(
        path, headers=owner.headers, json={"provider": "MOCK", "config": {"b": [1, 2]}}
    )
    assert (response.json()["data"]["provider"], response.json()["data"]["config"]) == (
        "mock",
        {"b": [1, 2]},
    )
    updated_at = response.json()["data"]["updated_at"]

    clock.advance(60)
    for no_op in (
        {},
        {"name": " after "},
        {"provider": "mock", "model": None},
        {"config": {"b": [1, 2]}},
    ):
        response = await client.patch(path, headers=owner.headers, json=no_op)
        assert response.status_code == 200
        assert response.json()["data"]["updated_at"] == updated_at
    current = (await client.get(path, headers=owner.headers)).json()["data"]
    assert current == with_stats(response.json()["data"])

    audit = await agent_audit(admin)
    assert [(action, details) for action, _, details in audit[1:]] == [
        ("agent.updated", {"fields": ["description", "model", "name", "provider"]}),
        ("agent.updated", {"fields": ["config", "provider"]}),
    ]
    assert {target for _, target, _ in audit} == {agent["id"]}


@pytest.mark.parametrize(
    "body",
    [
        {"status": "inactive"},
        {"source": "sdk"},
        {"id": "00000000-0000-0000-0000-000000000000"},
        {"created_at": "2020-01-01T00:00:00Z"},
        {"name": None},
        {"config": None},
        {"config": []},
        {"name": ""},
        {"description": "x\x00"},
    ],
)
async def test_patch_rejects_invalid_bodies(
    client: AsyncClient, owner: Member, admin: AsyncConnection, body: dict[str, Any]
) -> None:
    agent = await create_agent(client, owner)
    path = f"{AGENTS}/{agent['id']}"
    assert (await client.patch(path, headers=owner.headers, json=body)).status_code == 422
    assert (await client.get(path, headers=owner.headers)).json()["data"] == with_stats(agent)
    assert len(await agent_audit(admin)) == 1


async def test_activate_and_deactivate_are_idempotent(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    clock: FakeClock,
    admin: AsyncConnection,
) -> None:
    member = await add_member("member")
    agent = await create_agent(client, owner)
    path = f"{AGENTS}/{agent['id']}"

    clock.advance(10)
    first = await client.post(f"{path}/activate", headers=member.headers)
    assert first.status_code == 200
    assert first.json()["data"] == agent

    clock.advance(10)
    deactivated = (await client.post(f"{path}/deactivate", headers=member.headers)).json()["data"]
    assert (deactivated["status"], deactivated["updated_at"]) == ("inactive", _at(clock))
    clock.advance(10)
    again = await client.post(f"{path}/deactivate", headers=member.headers)
    assert again.status_code == 200
    assert again.json()["data"] == deactivated

    clock.advance(10)
    activated = (await client.post(f"{path}/activate", headers=owner.headers)).json()["data"]
    assert (activated["status"], activated["updated_at"]) == ("active", _at(clock))
    assert (await client.post(f"{path}/activate", headers=owner.headers)).json()[
        "data"
    ] == activated

    assert [(action, target) for action, target, _ in await agent_audit(admin)] == [
        ("agent.created", agent["id"]),
        ("agent.deactivated", agent["id"]),
        ("agent.activated", agent["id"]),
    ]
