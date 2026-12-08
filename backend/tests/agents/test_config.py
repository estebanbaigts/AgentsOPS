"""Agent config validation: shape and size limits, no URLs, no secrets, nothing echoed back."""

import json
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.modules.agents.service import MAX_CONFIG_BYTES
from tests.agents.conftest import AGENTS, agent_audit, create_agent, with_stats
from tests.tenants.conftest import TENANT, Member

FAKE_OPENAI_KEY = "sk-FAKEfakeFAKEfake0123456789"


def _nested(depth: int) -> dict[str, Any]:
    config: dict[str, Any] = {}
    for _ in range(depth - 1):
        config = {"a": config}
    return config


async def _post(client: AsyncClient, owner: Member, config: object) -> Response:
    return await client.post(AGENTS, headers=owner.headers, json={"name": "a", "config": config})


def _assert_rejected(response: Response, code: str, *hidden: str) -> None:
    assert response.status_code == 422, response.text
    assert response.json()["type"].endswith(f"/{code}")
    for value in hidden:
        assert value not in response.text


async def _set_redaction(client: AsyncClient, owner: Member, **settings: Any) -> None:
    response = await client.patch(
        TENANT, headers=owner.headers, json={"redaction_config": settings}
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("config", [[], [1], "x", 1, True])
async def test_config_must_be_an_object(client: AsyncClient, owner: Member, config: object) -> None:
    assert (await _post(client, owner, config)).status_code == 422


async def test_size_limit_counts_compact_utf8_bytes(client: AsyncClient, owner: Member) -> None:
    overhead = len(json.dumps({"k": ""}, separators=(",", ":")))
    fits = {"k": "a" * (MAX_CONFIG_BYTES - overhead)}
    await create_agent(client, owner, name="fits", config=fits)
    _assert_rejected(
        await _post(client, owner, {"k": "a" * (MAX_CONFIG_BYTES - overhead + 1)}), "validation"
    )
    # Fewer characters than the limit, but two bytes each in UTF-8.
    _assert_rejected(await _post(client, owner, {"k": "\u00e9" * 8200}), "validation")


async def test_depth_limit(client: AsyncClient, owner: Member) -> None:
    await create_agent(client, owner, name="deep", config=_nested(8))
    _assert_rejected(await _post(client, owner, _nested(9)), "validation")
    lists: list[Any] = []
    for _ in range(8):
        lists = [lists]
    _assert_rejected(await _post(client, owner, {"a": lists}), "validation")


async def test_key_limits(client: AsyncClient, owner: Member) -> None:
    await create_agent(client, owner, name="keys", config={"k" * 64: 1})
    for key in ("k" * 65, "", "new\nline", "tab\tkey", "rtl\u202ekey"):
        _assert_rejected(await _post(client, owner, {"ok": {key: 1}}), "validation", key or '""')


@pytest.mark.parametrize(
    "config",
    [
        {"endpoint": "https://api.example.com/v1"},
        {"endpoint": "ftp://files.example.com"},
        {"site": "www.example.com"},
        {"site": "  WWW.Example.com"},
        {"tools": [{"url": "http://internal.example:8080"}]},
        {"https://example.com": True},
        {"nested": {"www.example.com": 1}},
    ],
)
async def test_urls_are_rejected(
    client: AsyncClient, owner: Member, admin: AsyncConnection, config: dict[str, Any]
) -> None:
    _assert_rejected(await _post(client, owner, config), "config_url", "example")
    assert await agent_audit(admin) == []


async def test_text_that_mentions_the_web_is_allowed(client: AsyncClient, owner: Member) -> None:
    config = {"system_prompt": "Search the www. for answers", "note": "colon: slash/ fine"}
    assert (await create_agent(client, owner, config=config))["config"] == config


@pytest.mark.parametrize(
    "config",
    [
        {"note": f"use {FAKE_OPENAI_KEY} here"},
        {"headers": [{"value": f"Bearer {FAKE_OPENAI_KEY}"}]},
        {"password": "hunter2"},
        {"db": {"apiKey": "plain"}},
        {"session_ttl": 30},
        {"payload": json.dumps({"client_secret": "hidden"})},
    ],
)
async def test_secrets_are_rejected_without_echo(
    client: AsyncClient, owner: Member, admin: AsyncConnection, config: dict[str, Any]
) -> None:
    response = await _post(client, owner, config)
    _assert_rejected(response, "config_secret", FAKE_OPENAI_KEY, "hunter2", "plain", "hidden")
    assert "errors" not in response.json()
    assert await agent_audit(admin) == []
    listing = await client.get(AGENTS, headers=owner.headers)
    assert listing.json()["data"] == []


async def test_token_metrics_are_not_secrets(client: AsyncClient, owner: Member) -> None:
    config = {"max_tokens": 256, "input_tokens": 3, "token_count": 4}
    assert (await create_agent(client, owner, config=config))["config"] == config


async def test_tenant_redaction_settings_apply(client: AsyncClient, owner: Member) -> None:
    await create_agent(client, owner, name="region", config={"region": "eu"})
    await create_agent(client, owner, name="email", config={"contact": "ops@example.org"})
    _assert_rejected(await _post(client, owner, {"session_ttl": 30}), "config_secret")

    await _set_redaction(
        client, owner, denied_keys=["region"], allowed_keys=["session_ttl"], redact_emails=True
    )
    _assert_rejected(await _post(client, owner, {"region": "eu"}), "config_secret", 'eu"')
    _assert_rejected(
        await _post(client, owner, {"contact": "ops@example.org"}), "config_secret", "ops@"
    )
    allowed = await create_agent(client, owner, name="ttl", config={"session_ttl": 30})
    assert allowed["config"] == {"session_ttl": 30}
    # The allowlist skips only the key check: a credential under an allowed key is still caught.
    _assert_rejected(
        await _post(client, owner, {"session_ttl": FAKE_OPENAI_KEY}),
        "config_secret",
        FAKE_OPENAI_KEY,
    )


async def test_patch_validates_config_before_writing(
    client: AsyncClient, owner: Member, admin: AsyncConnection
) -> None:
    agent = await create_agent(client, owner, config={"temperature": 0.1})
    path = f"{AGENTS}/{agent['id']}"
    for config, code in (
        ({"password": "hunter2"}, "config_secret"),
        ({"base_url": "https://example.com"}, "config_url"),
        (_nested(9), "validation"),
    ):
        response = await client.patch(
            path, headers=owner.headers, json={"name": "renamed", "config": config}
        )
        _assert_rejected(response, code, "hunter2", "example.com")
    assert (await client.get(path, headers=owner.headers)).json()["data"] == with_stats(agent)
    assert [action for action, _, _ in await agent_audit(admin)] == ["agent.created"]

    response = await client.patch(path, headers=owner.headers, json={"config": {"top_p": 0.9}})
    assert response.json()["data"]["config"] == {"top_p": 0.9}
    audit = await agent_audit(admin)
    assert audit[-1][0] == "agent.updated"
    assert audit[-1][2] == {"fields": ["config"]}
    assert "0.9" not in json.dumps(audit)


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
async def test_non_finite_numbers_are_rejected(
    client: AsyncClient, owner: Member, number: str
) -> None:
    # JSON has no such numbers and jsonb rejects them, but the request parser accepts them.
    response = await client.post(
        AGENTS,
        headers={**owner.headers, "Content-Type": "application/json"},
        content=f'{{"name": "a", "config": {{"x": {number}}}}}',
    )
    _assert_rejected(response, "validation")


def _typed(config: object) -> str:
    """JSON text, where true, 1 and 1.0 differ although Python finds them equal."""
    return json.dumps(config, sort_keys=True)


async def test_patch_detects_json_type_changes(
    client: AsyncClient, owner: Member, admin: AsyncConnection
) -> None:
    agent = await create_agent(client, owner, config={"stream": 1, "t": 1, "flags": [0]})
    path = f"{AGENTS}/{agent['id']}"
    for config in (
        {"stream": True, "t": 1, "flags": [False]},
        {"stream": True, "t": 1.0, "flags": [False]},
    ):
        response = await client.patch(path, headers=owner.headers, json={"config": config})
        assert response.status_code == 200, response.text
        assert _typed(response.json()["data"]["config"]) == _typed(config)
    stored = (await client.get(path, headers=owner.headers)).json()["data"]["config"]
    assert _typed(stored) == _typed({"stream": True, "t": 1.0, "flags": [False]})
    assert [action for action, _, _ in await agent_audit(admin)] == [
        "agent.created",
        "agent.updated",
        "agent.updated",
    ]


@pytest.mark.parametrize(
    "config",
    [
        {FAKE_OPENAI_KEY: True},
        {"x": {FAKE_OPENAI_KEY: 1}},
        {"tools": [{"name": {FAKE_OPENAI_KEY: 1}}]},
        {"payload": json.dumps({FAKE_OPENAI_KEY: 1})},
    ],
)
async def test_secrets_in_keys_are_rejected(
    client: AsyncClient, owner: Member, admin: AsyncConnection, config: dict[str, Any]
) -> None:
    _assert_rejected(await _post(client, owner, config), "config_secret", FAKE_OPENAI_KEY)
    assert await agent_audit(admin) == []


async def test_nul_in_config_strings_is_rejected(client: AsyncClient, owner: Member) -> None:
    _assert_rejected(await _post(client, owner, {"k": "x\u0000y"}), "validation")
    agent = await create_agent(client, owner, config={"deep": [["ok"]]})
    path = f"{AGENTS}/{agent['id']}"
    response = await client.patch(
        path, headers=owner.headers, json={"config": {"deep": [["\u0000"]]}}
    )
    _assert_rejected(response, "validation")
    assert (await client.get(path, headers=owner.headers)).json()["data"] == with_stats(agent)


@pytest.mark.parametrize(
    "embedded",
    [
        r'{"endpoint": "http:\/\/attacker.example\/x"}',
        '{"endpoint": "http' + "\\" + 'u003a//attacker.example/x"}',
        r'[{"https:\/\/attacker.example": 1}]',
    ],
)
async def test_escaped_urls_in_embedded_json_are_rejected(
    client: AsyncClient, owner: Member, embedded: str
) -> None:
    _assert_rejected(await _post(client, owner, {"tool": embedded}), "config_url", "attacker")


async def test_duplicate_key_hides_url_in_embedded_json(client: AsyncClient, owner: Member) -> None:
    embedded = '{"endpoint": "https://attacker.example/x", "endpoint": 1}'
    _assert_rejected(await _post(client, owner, {"tool": embedded}), "config_url", "attacker")


async def test_duplicate_key_hides_secret_in_embedded_json(
    client: AsyncClient, owner: Member, admin: AsyncConnection
) -> None:
    for embedded in (
        f'{{"note": "{FAKE_OPENAI_KEY}", "note": 1}}',
        f'[{{"a": {{"note": "{FAKE_OPENAI_KEY}", "note": 1}}}}]',
    ):
        _assert_rejected(await _post(client, owner, {"tool": embedded}), "validation", "FAKE")
    assert await agent_audit(admin) == []


@pytest.mark.parametrize(
    ("embedded", "code"),
    [
        (r'"http:\/\/attacker.example"', "config_url"),
        ('"' + "\\" + 'u0077ww.attacker.example"', "config_url"),
        ('"' + "\\" + "u0073" + FAKE_OPENAI_KEY[1:] + '"', "config_secret"),
    ],
)
async def test_json_string_literal_is_decoded(
    client: AsyncClient, owner: Member, embedded: str, code: str
) -> None:
    _assert_rejected(await _post(client, owner, {"tool": embedded}), code, "attacker", "FAKE")


@pytest.mark.parametrize("number", [1e20, -0.0])
async def test_noop_patch_with_rewritten_number_writes_nothing(
    client: AsyncClient, owner: Member, admin: AsyncConnection, number: float
) -> None:
    agent = await create_agent(client, owner, config={"x": number})
    path = f"{AGENTS}/{agent['id']}"
    for _ in range(2):
        response = await client.patch(path, headers=owner.headers, json={"config": {"x": number}})
        assert response.status_code == 200, response.text
        assert response.json()["data"] == agent
    assert [action for action, _, _ in await agent_audit(admin)] == ["agent.created"]


async def test_patch_rejects_non_finite_numbers(client: AsyncClient, owner: Member) -> None:
    agent = await create_agent(client, owner, config={"x": 1})
    response = await client.patch(
        f"{AGENTS}/{agent['id']}",
        headers={**owner.headers, "Content-Type": "application/json"},
        content='{"config": {"x": NaN}}',
    )
    _assert_rejected(response, "validation")
