"""Application settings, read from AGENTOPS_* environment variables."""

import base64
import binascii
from enum import StrEnum
from functools import lru_cache
from typing import Final, Self
from urllib.parse import urlsplit

import httpx
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_BYTES: Final = 32
MASTER_KEY_BYTES: Final = 32
LOCAL_HOSTS: Final = frozenset({"localhost", "127.0.0.1", "::1"})
# The other registry names, which the OpenAI compatible provider must not shadow.
RESERVED_PROVIDERS: Final = frozenset({"mock", "anthropic"})
BROKER_SCHEMES: Final = frozenset({"redis", "rediss"})


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class Settings(BaseSettings):
    # hide_input_in_errors keeps rejected secret values out of validation error messages.
    model_config = SettingsConfigDict(
        env_prefix="AGENTOPS_", extra="ignore", frozen=True, hide_input_in_errors=True
    )

    environment: Environment = Environment.DEVELOPMENT
    log_level: str = "INFO"
    max_body_bytes: int = Field(default=1024 * 1024, ge=1024)
    # SecretStr keeps the embedded passwords out of reprs and logs.
    database_url: SecretStr
    database_auth_url: SecretStr
    redis_url: SecretStr
    jwt_secret: SecretStr
    # JSON in the environment, e.g. {"1": "..."}; the highest version signs new keys.
    api_key_peppers: dict[int, SecretStr]
    # Base64 (standard or url safe) of exactly 32 bytes; wraps the tenant data keys.
    master_key: SecretStr
    master_key_id: str = Field(min_length=1, max_length=64)
    # LLM providers: server side only, a provider is configured when its key is set.
    openai_compat_base_url: str = "https://api.openai.com/v1"
    openai_compat_api_key: SecretStr | None = None
    openai_compat_system: str = Field(default="openai", pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    anthropic_base_url: str = "https://api.anthropic.com"
    anthropic_api_key: SecretStr | None = None
    llm_mock_seed: int = 42
    # Worker: the Celery broker, required by the worker and beat only.
    celery_broker_url: SecretStr | None = None
    sdk_stale_timeout_min: int = Field(default=30, ge=1, le=1440)

    @field_validator("jwt_secret")
    @classmethod
    def _check_jwt_secret(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().encode()) < MIN_SECRET_BYTES:
            raise ValueError("must be at least 32 bytes")
        return value

    @field_validator("api_key_peppers")
    @classmethod
    def _check_peppers(cls, value: dict[int, SecretStr]) -> dict[int, SecretStr]:
        if not value:
            raise ValueError("at least one pepper is required")
        for version, pepper in value.items():
            # pepper_version is a smallint column.
            if not 1 <= version <= 32767:
                raise ValueError("pepper versions must be between 1 and 32767")
            if len(pepper.get_secret_value().encode()) < MIN_SECRET_BYTES:
                raise ValueError("each pepper must be at least 32 bytes")
        return value

    @field_validator("master_key")
    @classmethod
    def _check_master_key(cls, value: SecretStr) -> SecretStr:
        _decode_master_key(value.get_secret_value())
        return value

    @field_validator("master_key_id")
    @classmethod
    def _check_master_key_id(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("must be printable")
        return value

    @field_validator("openai_compat_system")
    @classmethod
    def _check_openai_compat_system(cls, value: str) -> str:
        if value in RESERVED_PROVIDERS:
            raise ValueError("must not be the name of another provider")
        return value

    @field_validator("openai_compat_api_key", "anthropic_api_key")
    @classmethod
    def _check_llm_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        # A stray newline or smart quote would end up in an HTTP header error with the key.
        if value is None:
            return value
        key = value.get_secret_value()
        if not (key.isascii() and key.isprintable() and key.split() == [key]):
            raise ValueError("must be printable ASCII without whitespace")
        return value

    @field_validator("celery_broker_url")
    @classmethod
    def _check_broker_url(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and urlsplit(value.get_secret_value()).scheme not in BROKER_SCHEMES:
            raise ValueError("must be a redis:// or rediss:// URL")
        return value

    @model_validator(mode="after")
    def _check_base_urls(self) -> Self:
        production = self.environment is Environment.PRODUCTION
        _check_base_url("openai_compat_base_url", self.openai_compat_base_url, production)
        _check_base_url("anthropic_base_url", self.anthropic_base_url, production)
        return self

    def master_key_bytes(self) -> bytes:
        return _decode_master_key(self.master_key.get_secret_value())

    def api_key_pepper_bytes(self) -> dict[int, bytes]:
        return {
            version: pepper.get_secret_value().encode()
            for version, pepper in self.api_key_peppers.items()
        }


def _decode_master_key(value: str) -> bytes:
    normalized = value.replace("-", "+").replace("_", "/")
    try:
        raw = base64.b64decode(normalized + "=" * (-len(normalized) % 4), validate=True)
    except binascii.Error:
        raise ValueError("must be base64") from None
    if len(raw) != MASTER_KEY_BYTES:
        raise ValueError("must decode to exactly 32 bytes")
    return raw


def _check_base_url(name: str, value: str, production: bool) -> None:
    # Messages name the setting only: the value could carry credentials.
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        raise ValueError(f"{name} is not a valid URL") from None
    if not value.isascii() or not value.isprintable() or " " in value:
        raise ValueError(f"{name} must be printable ASCII without spaces")
    try:
        # httpx sends the requests, so its ASCII host (not the IDNA decoded one) must agree.
        agrees = httpx.URL(value).raw_host.decode("ascii") == parts.hostname
    except httpx.InvalidURL:
        agrees = False
    if not agrees:
        raise ValueError(f"{name} is not a valid URL")
    if parts.scheme not in {"https", "http"} or not parts.hostname:
        raise ValueError(f"{name} must be an absolute https URL")
    if "@" in parts.netloc:
        raise ValueError(f"{name} must not contain credentials")
    if "?" in value or "#" in value:
        raise ValueError(f"{name} must not have a query or fragment")
    if parts.scheme == "http" and (production or parts.hostname not in LOCAL_HOSTS):
        raise ValueError(f"{name} must use https outside local development")


@lru_cache
def get_settings() -> Settings:
    return Settings()
