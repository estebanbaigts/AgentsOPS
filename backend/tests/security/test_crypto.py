from uuid import UUID, uuid4

import pytest

from agentops_server.security.crypto import (
    FORMAT_VERSION,
    DecryptionError,
    decrypt_json,
    decrypt_value,
    encrypt_json,
    encrypt_value,
    new_data_key,
    unwrap_data_key,
    wrap_data_key,
)

MASTER_KEY = b"m" * 32
MASTER_KEY_ID = "mk-1"
TENANT = UUID("01890000-0000-7000-8000-00000000000a")
OTHER_TENANT = UUID("01890000-0000-7000-8000-00000000000b")
ROW = UUID("01890000-0000-7000-8000-00000000000c")
DEK = b"d" * 32
PLAINTEXT = b"secret payload"


def lookup(version: int) -> bytes:
    return {1: DEK}[version]


def _encrypt(plaintext: bytes = PLAINTEXT) -> bytes:
    return encrypt_value(DEK, 1, TENANT, "spans", "attributes_enc", ROW, plaintext)


def _decrypt(blob: bytes) -> bytes:
    return decrypt_value(lookup, TENANT, "spans", "attributes_enc", ROW, blob)


def test_new_data_key() -> None:
    key = new_data_key()
    assert len(key) == 32
    assert key != new_data_key()


def test_wrap_round_trip() -> None:
    dek = new_data_key()
    wrapped = wrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, 1, dek)
    assert len(wrapped) == 12 + 32 + 16
    assert unwrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, 1, wrapped) == dek


@pytest.mark.parametrize(
    ("master_key", "master_key_id", "tenant", "version"),
    [
        (b"x" * 32, MASTER_KEY_ID, TENANT, 1),
        (MASTER_KEY, "mk-2", TENANT, 1),
        (MASTER_KEY, MASTER_KEY_ID, OTHER_TENANT, 1),
        (MASTER_KEY, MASTER_KEY_ID, TENANT, 2),
    ],
)
def test_unwrap_with_wrong_context_fails(
    master_key: bytes, master_key_id: str, tenant: UUID, version: int
) -> None:
    wrapped = wrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, 1, DEK)
    with pytest.raises(DecryptionError):
        unwrap_data_key(master_key, master_key_id, tenant, version, wrapped)


@pytest.mark.parametrize("cut", [0, 5, 12, 27, 59])
def test_unwrap_truncated_fails(cut: int) -> None:
    wrapped = wrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, 1, DEK)
    with pytest.raises(DecryptionError):
        unwrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, 1, wrapped[:cut])


def test_wrap_rejects_bad_key_sizes() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        wrap_data_key(b"m" * 16, MASTER_KEY_ID, TENANT, 1, DEK)
    with pytest.raises(ValueError, match="32 bytes"):
        wrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, 1, b"d" * 31)


@pytest.mark.parametrize("plaintext", [b"", PLAINTEXT, bytes(range(256)) * 10])
def test_value_round_trip(plaintext: bytes) -> None:
    assert _decrypt(_encrypt(plaintext)) == plaintext


def test_blob_layout() -> None:
    blob = encrypt_value(DEK, 7, TENANT, "spans", "attributes_enc", ROW, PLAINTEXT)
    assert blob[0] == FORMAT_VERSION
    assert blob[1:5] == (7).to_bytes(4, "big")
    assert len(blob) == 1 + 4 + 12 + len(PLAINTEXT) + 16


def test_encryptions_differ() -> None:
    first, second = _encrypt(), _encrypt()
    assert first != second
    assert first[5:17] != second[5:17]


@pytest.mark.parametrize(
    ("tenant", "table", "column", "row"),
    [
        (TENANT, "spans", "attributes_enc", uuid4()),
        (OTHER_TENANT, "spans", "attributes_enc", ROW),
        (TENANT, "executions", "attributes_enc", ROW),
        (TENANT, "spans", "input_enc", ROW),
        (TENANT, "spansattributes_enc", "", ROW),
        (TENANT, "span", "sattributes_enc", ROW),
    ],
)
def test_moved_ciphertext_fails(tenant: UUID, table: str, column: str, row: UUID) -> None:
    blob = _encrypt()
    with pytest.raises(DecryptionError):
        decrypt_value(lookup, tenant, table, column, row, blob)


def test_rewritten_dek_version_fails() -> None:
    blob = _encrypt()
    relabelled = blob[:1] + (2).to_bytes(4, "big") + blob[5:]
    same_key_any_version = {1: DEK, 2: DEK}
    with pytest.raises(DecryptionError):
        decrypt_value(
            same_key_any_version.__getitem__, TENANT, "spans", "attributes_enc", ROW, relabelled
        )


def test_unknown_dek_version_fails() -> None:
    blob = encrypt_value(DEK, 9, TENANT, "spans", "attributes_enc", ROW, PLAINTEXT)
    with pytest.raises(DecryptionError):
        _decrypt(blob)


def test_wrong_dek_fails() -> None:
    blob = _encrypt()
    with pytest.raises(DecryptionError):
        decrypt_value(lambda _: b"z" * 32, TENANT, "spans", "attributes_enc", ROW, blob)


def test_lookup_returning_bad_key_size_fails() -> None:
    blob = _encrypt()
    with pytest.raises(DecryptionError):
        decrypt_value(lambda _: b"z" * 16, TENANT, "spans", "attributes_enc", ROW, blob)


def test_unknown_format_version_fails() -> None:
    blob = _encrypt()
    with pytest.raises(DecryptionError):
        _decrypt(bytes([2]) + blob[1:])


@pytest.mark.parametrize("position", [5, 16, 17, 20, -17, -1])
def test_bit_flip_fails(position: int) -> None:
    blob = bytearray(_encrypt())
    blob[position] ^= 0x01
    with pytest.raises(DecryptionError):
        _decrypt(bytes(blob))


@pytest.mark.parametrize("cut", [0, 1, 5, 17, 32, -1])
def test_truncated_blob_fails(cut: int) -> None:
    blob = _encrypt()
    with pytest.raises(DecryptionError):
        _decrypt(blob[:cut])


def test_error_message_is_generic() -> None:
    with pytest.raises(DecryptionError) as exc_info:
        _decrypt(b"\x01" * 40)
    assert str(exc_info.value) == "decryption failed"
    assert exc_info.value.__cause__ is None


def test_encrypt_rejects_bad_dek_size() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        encrypt_value(b"d" * 16, 1, TENANT, "spans", "attributes_enc", ROW, PLAINTEXT)


def test_json_round_trip_is_compact_and_ordered() -> None:
    value = {"b": 1, "a": ["é", None, True]}
    blob = encrypt_json(DEK, 1, TENANT, "spans", "attributes_enc", ROW, value)
    assert decrypt_json(lookup, TENANT, "spans", "attributes_enc", ROW, blob) == value
    raw = _decrypt(blob)
    assert raw == '{"b":1,"a":["é",null,true]}'.encode()


def test_decrypt_json_rejects_non_json_plaintext() -> None:
    blob = _encrypt(b"\xff not json")
    with pytest.raises(DecryptionError):
        decrypt_json(lookup, TENANT, "spans", "attributes_enc", ROW, blob)


@pytest.mark.parametrize("version", [0, 0xFFFFFFFF])
def test_version_boundaries_round_trip(version: int) -> None:
    wrapped = wrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, version, DEK)
    assert unwrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, version, wrapped) == DEK
    blob = encrypt_value(DEK, version, TENANT, "spans", "attributes_enc", ROW, PLAINTEXT)
    assert decrypt_value(lambda _: DEK, TENANT, "spans", "attributes_enc", ROW, blob) == PLAINTEXT


@pytest.mark.parametrize("version", [-1, 0x100000000, True])
def test_out_of_range_version_is_rejected(version: int) -> None:
    with pytest.raises(ValueError, match="32 bit unsigned"):
        encrypt_value(DEK, version, TENANT, "spans", "attributes_enc", ROW, PLAINTEXT)
    with pytest.raises(ValueError, match="32 bit unsigned"):
        wrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, version, DEK)
    wrapped = wrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, 1, DEK)
    with pytest.raises(DecryptionError):
        unwrap_data_key(MASTER_KEY, MASTER_KEY_ID, TENANT, version, wrapped)
