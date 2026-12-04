"""Envelope encryption: a master key wraps tenant DEKs, DEK subkeys encrypt single values."""

import json
import os
import struct
from collections.abc import Callable
from typing import Any, Final
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

FORMAT_VERSION: Final = 1
KEY_BYTES: Final = 32
NONCE_BYTES: Final = 12
TAG_BYTES: Final = 16
_HEADER: Final = struct.Struct(">BI")
_GENERIC_MESSAGE: Final = "decryption failed"
_MAX_VERSION: Final = 0xFFFFFFFF


class DecryptionError(Exception):
    """The blob could not be authenticated or decrypted."""


def _length_prefixed(*fields: bytes | str | int | UUID) -> bytes:
    out = bytearray()
    for value in fields:
        if isinstance(value, UUID):
            raw = value.bytes
        elif isinstance(value, str):
            raw = value.encode()
        elif isinstance(value, int):
            if isinstance(value, bool) or not 0 <= value <= _MAX_VERSION:
                raise ValueError("version must be an int in the 32 bit unsigned range")
            raw = value.to_bytes(4, "big")
        else:
            raw = value
        out += len(raw).to_bytes(4, "big") + raw
    return bytes(out)


def _require_key(key: bytes) -> None:
    if len(key) != KEY_BYTES:
        raise ValueError("key must be 32 bytes")


def new_data_key() -> bytes:
    return os.urandom(KEY_BYTES)


def wrap_data_key(
    master_key: bytes, master_key_id: str, tenant_id: UUID, version: int, dek: bytes
) -> bytes:
    _require_key(master_key)
    _require_key(dek)
    nonce = os.urandom(NONCE_BYTES)
    aad = _length_prefixed(tenant_id, version, master_key_id)
    return nonce + AESGCM(master_key).encrypt(nonce, dek, aad)


def unwrap_data_key(
    master_key: bytes, master_key_id: str, tenant_id: UUID, version: int, wrapped: bytes
) -> bytes:
    _require_key(master_key)
    try:
        aad = _length_prefixed(tenant_id, version, master_key_id)
        dek = AESGCM(master_key).decrypt(wrapped[:NONCE_BYTES], wrapped[NONCE_BYTES:], aad)
    except (InvalidTag, ValueError):
        raise DecryptionError(_GENERIC_MESSAGE) from None
    if len(dek) != KEY_BYTES:
        raise DecryptionError(_GENERIC_MESSAGE)
    return dek


def _subkey(dek: bytes, table: str, column: str, row_id: UUID) -> bytes:
    _require_key(dek)
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_BYTES,
        salt=None,
        info=_length_prefixed(table, column, row_id),
    )
    return hkdf.derive(dek)


def encrypt_value(  # noqa: PLR0917
    dek: bytes,
    dek_version: int,
    tenant_id: UUID,
    table: str,
    column: str,
    row_id: UUID,
    plaintext: bytes,
) -> bytes:
    subkey = _subkey(dek, table, column, row_id)
    nonce = os.urandom(NONCE_BYTES)
    aad = _length_prefixed(FORMAT_VERSION, tenant_id, table, column, row_id, dek_version)
    header = _HEADER.pack(FORMAT_VERSION, dek_version)
    return header + nonce + AESGCM(subkey).encrypt(nonce, plaintext, aad)


def decrypt_value(  # noqa: PLR0917
    lookup_dek: Callable[[int], bytes],
    tenant_id: UUID,
    table: str,
    column: str,
    row_id: UUID,
    blob: bytes,
) -> bytes:
    """Decrypt a blob; lookup_dek raises LookupError for an unknown DEK version."""
    if len(blob) < _HEADER.size + NONCE_BYTES + TAG_BYTES:
        raise DecryptionError(_GENERIC_MESSAGE)
    format_version, dek_version = _HEADER.unpack_from(blob)
    if format_version != FORMAT_VERSION:
        raise DecryptionError(_GENERIC_MESSAGE)
    nonce = blob[_HEADER.size : _HEADER.size + NONCE_BYTES]
    ciphertext = blob[_HEADER.size + NONCE_BYTES :]
    aad = _length_prefixed(FORMAT_VERSION, tenant_id, table, column, row_id, dek_version)
    try:
        subkey = _subkey(lookup_dek(dek_version), table, column, row_id)
        return AESGCM(subkey).decrypt(nonce, ciphertext, aad)
    except (LookupError, ValueError, InvalidTag):
        raise DecryptionError(_GENERIC_MESSAGE) from None


def encrypt_json(  # noqa: PLR0917
    dek: bytes,
    dek_version: int,
    tenant_id: UUID,
    table: str,
    column: str,
    row_id: UUID,
    value: Any,
) -> bytes:
    plaintext = json.dumps(value, separators=(",", ":"), sort_keys=False, ensure_ascii=False)
    return encrypt_value(dek, dek_version, tenant_id, table, column, row_id, plaintext.encode())


def decrypt_json(  # noqa: PLR0917
    lookup_dek: Callable[[int], bytes],
    tenant_id: UUID,
    table: str,
    column: str,
    row_id: UUID,
    blob: bytes,
) -> Any:
    plaintext = decrypt_value(lookup_dek, tenant_id, table, column, row_id, blob)
    try:
        return json.loads(plaintext.decode())
    except ValueError:
        raise DecryptionError(_GENERIC_MESSAGE) from None
