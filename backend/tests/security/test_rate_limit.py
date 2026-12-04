"""Sliding window limiter and pre-auth middleware against the real Redis."""

import asyncio
import hashlib

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from structlog.testing import capture_logs

from agentops_server.core.errors import RateLimitedError
from agentops_server.main import create_app
from agentops_server.security.rate_limit import (
    LOGIN_EMAIL,
    LOGIN_IP,
    PRE_AUTH_IP,
    USER_PRINCIPAL,
    Bucket,
    RateLimiter,
    RateLimiterUnavailableError,
    email_key,
    ip_key,
)
from tests.conftest import DOWN_REDIS_URL, FakeClock, offline_settings

BUCKET = Bucket("test", 3, 10)


async def test_window_boundaries_and_retry_after(redis: Redis, clock: FakeClock) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(3):
        assert await limiter.retry_after(BUCKET, "k") == 0
    assert await limiter.retry_after(BUCKET, "k") == 10
    clock.advance(4)
    assert await limiter.retry_after(BUCKET, "k") == 6
    clock.advance(5.999)
    assert await limiter.retry_after(BUCKET, "k") == 1
    # Exactly one window after the first hits, they no longer count.
    clock.advance(0.001)
    assert await limiter.retry_after(BUCKET, "k") == 0


async def test_rejected_hits_are_not_counted(redis: Redis, clock: FakeClock) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(3):
        await limiter.retry_after(BUCKET, "k")
    clock.advance(5)
    for _ in range(5):
        assert await limiter.retry_after(BUCKET, "k") == 5
    clock.advance(5)
    assert await limiter.retry_after(BUCKET, "k") == 0


async def test_keys_and_buckets_are_independent(redis: Redis, clock: FakeClock) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(3):
        await limiter.retry_after(BUCKET, "a")
    assert await limiter.retry_after(BUCKET, "a") > 0
    assert await limiter.retry_after(BUCKET, "b") == 0
    assert await limiter.retry_after(Bucket("other", 3, 10), "a") == 0


async def test_atomic_under_concurrency(redis: Redis, clock: FakeClock) -> None:
    limiter = RateLimiter(redis, clock)
    bucket = Bucket("burst", 10, 60)
    results = await asyncio.gather(*(limiter.retry_after(bucket, "k") for _ in range(50)))
    assert results.count(0) == 10
    assert await redis.zcard("ao:rl:burst:k") == 10


async def test_key_expires_with_the_window(redis: Redis, clock: FakeClock) -> None:
    await RateLimiter(redis, clock).retry_after(BUCKET, "k")
    assert 0 < await redis.pttl("ao:rl:test:k") <= 10_000


async def test_email_never_appears_in_keys(redis: Redis, clock: FakeClock) -> None:
    key = email_key("  Alice@Example.com ")
    assert key == hashlib.sha256(b"alice@example.com").hexdigest()
    await RateLimiter(redis, clock).retry_after(LOGIN_EMAIL, key)
    keys = [k.decode() async for k in redis.scan_iter(match="ao:*")]
    assert keys == [f"ao:rl:login_email:{key}"]


async def test_enforce_raises_with_retry_after(redis: Redis, clock: FakeClock) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(3):
        await limiter.enforce(BUCKET, "k")
    with pytest.raises(RateLimitedError) as caught:
        await limiter.enforce(BUCKET, "k")
    assert caught.value.headers == {"Retry-After": "10"}


async def test_redis_down_auth_buckets_fail_closed(clock: FakeClock) -> None:
    down = Redis.from_url(DOWN_REDIS_URL.get_secret_value())
    try:
        with pytest.raises(RateLimiterUnavailableError) as caught:
            await RateLimiter(down, clock).enforce(LOGIN_IP, "203.0.113.7")
    finally:
        await down.aclose()
    assert caught.value.status == 503
    assert caught.value.code == "rate_limiter_unavailable"


async def test_redis_down_general_buckets_fail_open(clock: FakeClock) -> None:
    down = Redis.from_url(DOWN_REDIS_URL.get_secret_value())
    try:
        with capture_logs() as logs:
            for bucket in (PRE_AUTH_IP, USER_PRINCIPAL):
                await RateLimiter(down, clock).enforce(bucket, "k")
    finally:
        await down.aclose()
    assert [(log["event"], log["log_level"]) for log in logs] == [
        ("rate_limiter_unavailable", "warning")
    ] * 2


async def test_middleware_limits_api_routes_per_ip(
    client: AsyncClient, redis: Redis, clock: FakeClock
) -> None:
    response = await client.get("/api/v1/nope")
    assert response.status_code == 404
    assert await redis.zcard("ao:rl:ip:127.0.0.1") == 1

    now_ms = int(clock.now.timestamp() * 1000)
    await redis.zadd("ao:rl:ip:127.0.0.1", {f"m{i}": now_ms for i in range(PRE_AUTH_IP.limit)})
    limited = await client.get("/api/v1/nope")
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "60"
    assert limited.headers["content-type"] == "application/problem+json"
    body = limited.json()
    assert body["type"] == "https://agentops.dev/errors/rate_limited"
    assert body["request_id"] == limited.headers["x-request-id"]

    assert (await client.get("/api/v1/healthz")).status_code == 200
    assert (await client.get("/api/v1/readyz")).status_code == 200


async def test_middleware_fails_open_without_redis() -> None:
    app = create_app(offline_settings())
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://t") as ac:
            with capture_logs() as logs:
                response = await ac.get("/api/v1/nope")
    finally:
        await app.state.redis.aclose()
        await app.state.db.dispose()
    assert response.status_code == 404
    assert any(log["event"] == "rate_limiter_unavailable" for log in logs)


@pytest.mark.parametrize(
    ("host", "key"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:abcd:ef01:2345:6789", "2001:db8:1:2::/64"),
        (None, "unknown"),
        ("testclient", "testclient"),
    ],
)
def test_ip_key_groups_ipv6_by_64(host: str | None, key: str) -> None:
    assert ip_key(host) == key


async def test_middleware_keys_ipv6_by_64(app: FastAPI, redis: Redis) -> None:
    for host in ("2001:db8:1:2::1", "2001:db8:1:2::2"):
        transport = ASGITransport(app=app, client=(host, 4242))
        async with AsyncClient(transport=transport, base_url="https://t") as ac:
            await ac.get("/api/v1/nope")
    assert await redis.zcard("ao:rl:ip:2001:db8:1:2::/64") == 2


async def test_multi_bucket_hit_is_all_or_nothing(redis: Redis, clock: FakeClock) -> None:
    limiter = RateLimiter(redis, clock)
    small, large = Bucket("small", 1, 10), Bucket("large", 5, 10)
    assert await limiter.retry_after_all([(large, "k"), (small, "k")]) == 0
    clock.advance(4)
    assert await limiter.retry_after_all([(large, "k"), (small, "k")]) == 6
    assert await redis.zcard("ao:rl:large:k") == 1
