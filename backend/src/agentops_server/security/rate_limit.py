"""Sliding window rate limits in Redis, and the pre-auth per IP middleware.

Each bucket key is a sorted set of hit timestamps in milliseconds. One Lua script
drops expired hits and counts in every bucket of the request, then records the hit
in all of them only when all allow it, so concurrent requests never exceed a limit
and a rejected request uses up no bucket.
"""

import hashlib
import ipaddress
import math
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from agentops_server.core.clock import Clock
from agentops_server.core.errors import (
    RateLimitedError,
    ServiceUnavailableError,
    app_error_response,
)

KEY_PREFIX: Final = "ao:rl:"
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)

logger = structlog.get_logger(__name__)

_SLIDING_WINDOW: Final = """
local now = tonumber(ARGV[1])
local wait = 0
for i, key in ipairs(KEYS) do
  local window = tonumber(ARGV[2 * i + 1])
  redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
  if redis.call('ZCARD', key) >= tonumber(ARGV[2 * i + 2]) then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    wait = math.max(wait, tonumber(oldest[2]) + window - now)
  end
end
if wait > 0 then
  return wait
end
for i, key in ipairs(KEYS) do
  redis.call('ZADD', key, now, ARGV[2])
  redis.call('PEXPIRE', key, tonumber(ARGV[2 * i + 1]))
end
return 0
"""


@dataclass(frozen=True, slots=True)
class Bucket:
    name: str
    limit: int
    window_seconds: int
    # Auth buckets fail closed; general traffic must not go down with Redis.
    fail_open: bool = False


PRE_AUTH_IP: Final = Bucket("ip", 1200, 60, fail_open=True)
REGISTER_IP: Final = Bucket("register_ip", 10, 3600)
LOGIN_IP: Final = Bucket("login_ip", 30, 60)
LOGIN_EMAIL_IP: Final = Bucket("login_email_ip", 10, 900)
LOGIN_EMAIL: Final = Bucket("login_email", 50, 900)
REFRESH_IP: Final = Bucket("refresh_ip", 120, 60)
CHANGE_PASSWORD_USER: Final = Bucket("change_password_user", 5, 900)
INVITE_TENANT: Final = Bucket("invite_tenant", 100, 3600)
ACCEPT_USER: Final = Bucket("accept_user", 10, 900)
USER_PRINCIPAL: Final = Bucket("user", 600, 60, fail_open=True)
API_KEY_PRINCIPAL: Final = Bucket("api_key", 1200, 60, fail_open=True)

_UNLIMITED_PATHS: Final = frozenset({"/api/v1/healthz", "/api/v1/readyz"})


class RateLimiterUnavailableError(ServiceUnavailableError):
    code, title = "rate_limiter_unavailable", "Rate limiter unavailable"


def ip_key(host: str | None) -> str:
    """Bucket key for a client address: an IPv6 client controls its whole /64."""
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return host or "unknown"
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(address) >> 64 << 64, 64)))
    return str(address)


def email_key(email: str) -> str:
    """Bucket key for an email: Redis keys never hold the address itself."""
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


class RateLimiter:
    def __init__(self, redis: Redis, clock: Clock) -> None:
        self._clock = clock
        self._script = redis.register_script(_SLIDING_WINDOW)

    async def retry_after(self, bucket: Bucket, key: str) -> int:
        """Records a hit and returns 0 when allowed, else the seconds to wait. Raises RedisError."""
        return await self.retry_after_all([(bucket, key)])

    async def retry_after_all(self, hits: Sequence[tuple[Bucket, str]]) -> int:
        """Like retry_after, but records the hit in every bucket or in none."""
        # Integer arithmetic: float timestamps can land one millisecond early.
        now_ms = (self._clock() - _EPOCH) // timedelta(milliseconds=1)
        limits = [n for bucket, _ in hits for n in (bucket.window_seconds * 1000, bucket.limit)]
        wait_ms = await self._script(
            keys=[f"{KEY_PREFIX}{bucket.name}:{key}" for bucket, key in hits],
            args=[now_ms, secrets.token_hex(8), *limits],
        )
        return 0 if int(wait_ms) <= 0 else max(1, math.ceil(int(wait_ms) / 1000))

    async def enforce(self, bucket: Bucket, key: str) -> None:
        """Raises RateLimitedError over the limit; on Redis errors applies the bucket policy."""
        await self.enforce_all([(bucket, key)])

    async def enforce_all(self, hits: Sequence[tuple[Bucket, str]]) -> None:
        """Like enforce over several buckets; fails open only when every bucket does."""
        try:
            wait = await self.retry_after_all(hits)
        except RedisError:
            if not all(bucket.fail_open for bucket, _ in hits):
                raise RateLimiterUnavailableError from None
            logger.warning("rate_limiter_unavailable", bucket=hits[0][0].name)
            return
        if wait:
            raise RateLimitedError(headers={"Retry-After": str(wait)})


class PreAuthRateLimitMiddleware:
    """Per client IP limit on /api/v1, applied before any authentication work."""

    def __init__(self, app: ASGIApp, limiter: RateLimiter) -> None:
        self.app = app
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] == "http" and path.startswith("/api/v1/") and path not in _UNLIMITED_PATHS:
            client = scope.get("client")
            try:
                await self.limiter.enforce(PRE_AUTH_IP, ip_key(client[0] if client else None))
            except RateLimitedError as exc:
                await app_error_response(Request(scope), exc)(scope, receive, send)
                return
        await self.app(scope, receive, send)
