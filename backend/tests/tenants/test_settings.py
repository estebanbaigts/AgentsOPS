"""GET and PATCH /tenant: shape, validation, owner only fields and the settings audit row."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.modules.tenants.router import KNOWN_PROVIDERS
from tests.conftest import bearer
from tests.tenants.conftest import TENANT, AddMember, Member


async def _api_key(client: AsyncClient, owner: Member, scopes: list[str]) -> dict[str, str]:
    response = await client.post(
        "/api/v1/api-keys", headers=owner.headers, json={"name": "k", "scopes": scopes}
    )
    assert response.status_code == 201
    return bearer(response.json()["data"]["key"])


async def _audit_details(admin: AsyncConnection) -> list[dict[str, Any]]:
    rows = (
        await admin.scalars(
            text(
                "SELECT details FROM audit_logs WHERE action = 'tenant.settings_updated' "
                "ORDER BY created_at, id"
            )
        )
    ).all()
    await admin.rollback()
    return list(rows)


async def test_get_tenant_for_viewers_and_read_keys(
    client: AsyncClient, owner: Member, add_member: AddMember
) -> None:
    viewer = await add_member("viewer")
    response = await client.get(TENANT, headers=viewer.headers)
    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data) == {
        "id",
        "name",
        "slug",
        "is_demo",
        "retention_days",
        "redaction_config",
        "allowed_providers",
        "quotas",
        "created_at",
    }
    assert data["id"] == owner.tenant_id
    assert data["name"] == "Acme"
    assert data["retention_days"] == 30
    assert data["allowed_providers"] == ["mock"]

    read_key = await _api_key(client, owner, ["read"])
    assert (await client.get(TENANT, headers=read_key)).json()["data"] == data
    ingest_key = await _api_key(client, owner, ["ingest"])
    assert (await client.get(TENANT, headers=ingest_key)).status_code == 403
    assert (await client.get(TENANT)).status_code == 401


async def test_admin_updates_settings_with_one_audit_row(
    client: AsyncClient, owner: Member, add_member: AddMember, admin: AsyncConnection
) -> None:
    admin_user = await add_member("admin")
    body = {
        "name": "  Acme Labs ",
        "retention_days": 90,
        "redaction_config": {"denied_keys": ["ssn"], "redact_emails": True},
    }
    response = await client.patch(TENANT, headers=admin_user.headers, json=body)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["name"] == "Acme Labs"
    assert data["retention_days"] == 90
    assert data["redaction_config"] == {"denied_keys": ["ssn"], "redact_emails": True}
    assert (await client.get(TENANT, headers=owner.headers)).json()["data"] == data

    # Sending the same values again changes nothing and writes no second row.
    again = await client.patch(TENANT, headers=admin_user.headers, json=body)
    assert again.json()["data"] == data
    only_retention = await client.patch(
        TENANT, headers=admin_user.headers, json={"name": "Acme Labs", "retention_days": 7}
    )
    assert only_retention.json()["data"]["retention_days"] == 7
    assert await _audit_details(admin) == [
        {
            "name": "Acme Labs",
            "retention_days": 90,
            "redaction_config": {"denied_keys": ["ssn"], "redact_emails": True},
        },
        {"retention_days": 7},
    ]


@pytest.mark.parametrize(
    "body",
    [
        {"allowed_providers": ["mock", "openai"]},
        {"quotas": {"max_concurrent_runs": 5}},
        {"name": "Renamed", "quotas": {"max_tokens_per_day": 10}},
    ],
)
async def test_admin_cannot_change_owner_fields(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    admin: AsyncConnection,
    body: dict[str, Any],
) -> None:
    admin_user = await add_member("admin")
    before = (await client.get(TENANT, headers=owner.headers)).json()["data"]
    response = await client.patch(TENANT, headers=admin_user.headers, json=body)
    assert response.status_code == 403
    assert (await client.get(TENANT, headers=owner.headers)).json()["data"] == before
    assert await _audit_details(admin) == []
    # Sending the current value is not a change, so an admin may include it.
    unchanged = await client.patch(
        TENANT, headers=admin_user.headers, json={"allowed_providers": ["mock"], "quotas": {}}
    )
    assert unchanged.status_code == 200


async def test_owner_changes_providers_and_quotas(
    client: AsyncClient, owner: Member, admin: AsyncConnection
) -> None:
    body = {
        "allowed_providers": list(KNOWN_PROVIDERS),
        "quotas": {
            "max_concurrent_runs": 1000,
            "max_tokens_per_day": 10**12,
            "max_cost_usd_per_day": "12.50",
        },
    }
    response = await client.patch(TENANT, headers=owner.headers, json=body)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["allowed_providers"] == ["mock", "openai", "anthropic"]
    assert data["quotas"] == {
        "max_concurrent_runs": 1000,
        "max_tokens_per_day": 10**12,
        "max_cost_usd_per_day": "12.50",
    }
    assert await _audit_details(admin) == [{**body}]


@pytest.mark.parametrize(
    "body",
    [
        {"unknown": 1},
        {"slug": "new-slug"},
        {"name": None},
        {"name": ""},
        {"name": "x" * 101},
        {"name": "a\u0000b"},
        {"name": "Ac\u0085me"},
        {"name": "Acme\u202eevil"},
        {"name": "Acme\u2066x\u2069"},
        {"name": "line\u2028break"},
        {"retention_days": True},
        {"retention_days": 5.0},
        {"retention_days": "5"},
        {"retention_days": 0},
        {"retention_days": 3651},
        {"retention_days": None},
        {"redaction_config": None},
        {"redaction_config": {"denied_keys": ["k"] * 101}},
        {"redaction_config": {"denied_keys": [""]}},
        {"redaction_config": {"allowed_keys": ["x" * 65]}},
        {"redaction_config": {"allowed_keys": ["a\u001bb"]}},
        {"redaction_config": {"denied_keys": ["k\u009b31m"]}},
        {"redaction_config": {"denied_keys": ["k\u202e"]}},
        {"redaction_config": {"redact_emails": "yes"}},
        {"redaction_config": {"redact_phones": 1}},
        {"redaction_config": {"redact_emails": None}},
        {"redaction_config": {"redact_phones": "maybe"}},
        {"redaction_config": {"other": True}},
        {"allowed_providers": ["gemini"]},
        {"allowed_providers": ["mock", "mock"]},
        {"allowed_providers": None},
        {"quotas": {"max_concurrent_runs": 0}},
        {"quotas": {"max_concurrent_runs": 1001}},
        {"quotas": {"max_concurrent_runs": True}},
        {"quotas": {"max_tokens_per_day": 10.0}},
        {"quotas": {"max_tokens_per_day": 0}},
        {"quotas": {"max_tokens_per_day": 10**12 + 1}},
        {"quotas": {"max_cost_usd_per_day": 0}},
        {"quotas": {"max_cost_usd_per_day": "1000000.01"}},
        {"quotas": {"max_cost_usd_per_day": "0.0000001"}},
        {"quotas": {"max_cost_usd_per_day": "NaN"}},
        {"quotas": {"other": 1}},
        {"quotas": None},
    ],
)
async def test_patch_validation(
    client: AsyncClient, owner: Member, admin: AsyncConnection, body: dict[str, Any]
) -> None:
    response = await client.patch(TENANT, headers=owner.headers, json=body)
    assert response.status_code == 422, body
    assert await _audit_details(admin) == []


async def test_patch_needs_an_admin_user(
    client: AsyncClient, owner: Member, add_member: AddMember
) -> None:
    member = await add_member("member")
    assert (await client.patch(TENANT, headers=member.headers, json={})).status_code == 403
    read_key = await _api_key(client, owner, ["read", "ingest"])
    assert (await client.patch(TENANT, headers=read_key, json={})).status_code == 403
    empty = await client.patch(TENANT, headers=owner.headers, json={})
    assert empty.status_code == 200
    assert empty.json()["data"]["name"] == "Acme"
