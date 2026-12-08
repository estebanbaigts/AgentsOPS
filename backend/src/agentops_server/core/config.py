"""Application settings, read from AGENTOPS_* environment variables."""

import base64
import binascii
from enum import StrEnum
from functools import lru_cache
from typing import Final

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_BYTES: Final = 32
MASTER_KEY_BYTES: Final = 32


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


@lru_cache
def get_settings() -> Settings:
    return Settings()
