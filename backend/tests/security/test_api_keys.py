import re

import pytest

from agentops_server.security.api_keys import (
    InvalidApiKeyError,
    VerifyResult,
    generate_api_key,
    hash_secret,
    parse_api_key,
    verify_api_key,
)

PEPPER_1 = b"1" * 32
PEPPER_2 = b"2" * 32
PEPPERS = {1: PEPPER_1}
SECRET = "0123456789abcdef" * 4
VALID = f"aok_abcd1234_{SECRET}"
INVALID = VerifyResult(valid=False, needs_rehash=False)


def test_generated_key_shape() -> None:
    key = generate_api_key(PEPPERS, 1)
    assert re.fullmatch(r"aok_[a-z0-9]{8}_[0-9a-f]{64}", key.full_key)
    prefix, secret = parse_api_key(key.full_key)
    assert prefix == key.prefix
    assert key.secret_hash == hash_secret(PEPPER_1, prefix, secret)
    assert key.pepper_version == 1
    assert key.full_key not in repr(key)


def test_generated_keys_differ() -> None:
    assert generate_api_key(PEPPERS, 1).full_key != generate_api_key(PEPPERS, 1).full_key


def test_generate_unknown_version_rejected() -> None:
    with pytest.raises(ValueError, match="not configured"):
        generate_api_key(PEPPERS, 2)


def test_parse_valid() -> None:
    assert parse_api_key(VALID) == ("abcd1234", SECRET)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        VALID[:-1],
        VALID + "0",
        f"aok_abcd123_{SECRET}0",
        f"aok_abcd12345_{SECRET[:-1]}",
        f"aok_abc_defg_{SECRET}",
        f"aok_abcd1234_{SECRET[:-1]}_",
        f"aok_ABCD1234_{SECRET}",
        f"aok_abcd1234_{SECRET.upper()}",
        f"aok_abcd1234_{SECRET[:-1]}g",
        f"aok_abcd-234_{SECRET}",
        f"aok_abcd123{chr(0x661)}_{SECRET}",
        f"AOK_abcd1234_{SECRET}",
        f"aak_abcd1234_{SECRET}",
        f"aok-abcd1234_{SECRET}",
        f" aok_abcd1234_{SECRET[:-1]}",
    ],
)
def test_parse_rejects_malformed(raw: str) -> None:
    with pytest.raises(InvalidApiKeyError):
        parse_api_key(raw)


def test_verify_valid_current_pepper() -> None:
    key = generate_api_key(PEPPERS, 1)
    result = verify_api_key(key.full_key, key.prefix, key.secret_hash, 1, PEPPERS)
    assert result == VerifyResult(valid=True, needs_rehash=False)


def test_verify_wrong_secret() -> None:
    key = generate_api_key(PEPPERS, 1)
    last = key.full_key[-1]
    wrong = key.full_key[:-1] + ("0" if last != "0" else "1")
    assert verify_api_key(wrong, key.prefix, key.secret_hash, 1, PEPPERS) == INVALID


def test_verify_prefix_mismatch() -> None:
    key = generate_api_key(PEPPERS, 1)
    other_prefix = "zzzzzzzz" if key.prefix != "zzzzzzzz" else "yyyyyyyy"
    assert verify_api_key(key.full_key, other_prefix, key.secret_hash, 1, PEPPERS) == INVALID


def test_verify_wrong_pepper() -> None:
    key = generate_api_key(PEPPERS, 1)
    swapped = {1: PEPPER_2}
    assert verify_api_key(key.full_key, key.prefix, key.secret_hash, 1, swapped) == INVALID


def test_previous_pepper_accepted_with_rehash() -> None:
    key = generate_api_key(PEPPERS, 1)
    rotated = {1: PEPPER_1, 2: PEPPER_2}
    result = verify_api_key(key.full_key, key.prefix, key.secret_hash, 1, rotated)
    assert result == VerifyResult(valid=True, needs_rehash=True)


def test_unknown_or_retired_version_invalid() -> None:
    key = generate_api_key(PEPPERS, 1)
    assert verify_api_key(key.full_key, key.prefix, key.secret_hash, 3, PEPPERS) == INVALID
    retired = {2: PEPPER_2}
    assert verify_api_key(key.full_key, key.prefix, key.secret_hash, 1, retired) == INVALID


def test_verify_malformed_raw_is_invalid() -> None:
    key = generate_api_key(PEPPERS, 1)
    assert verify_api_key("garbage", key.prefix, key.secret_hash, 1, PEPPERS) == INVALID


def test_hash_secret_is_bound_to_prefix_and_pepper() -> None:
    base = hash_secret(PEPPER_1, "abcd1234", SECRET)
    assert len(base) == 32
    assert hash_secret(PEPPER_1, "abcd1235", SECRET) != base
    assert hash_secret(PEPPER_2, "abcd1234", SECRET) != base


def test_short_pepper_rejected() -> None:
    short = b"p" * 31
    with pytest.raises(ValueError, match="32 bytes"):
        hash_secret(short, "abcd1234", SECRET)
    with pytest.raises(ValueError, match="32 bytes"):
        generate_api_key({1: short}, 1)
    with pytest.raises(ValueError, match="32 bytes"):
        verify_api_key(VALID, "abcd1234", b"", 1, {1: short})
