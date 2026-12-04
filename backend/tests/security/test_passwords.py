import asyncio
import threading
import time

import pytest
from argon2 import PasswordHasher

from agentops_server.security import passwords
from agentops_server.security.passwords import (
    HashingBusyError,
    PasswordPolicyError,
    configure_hashing_concurrency,
    hash_password,
    needs_rehash,
    run_bounded,
    validate_password_policy,
    verify_dummy,
    verify_password,
)

PARAMS = "$argon2id$v=19$m=19456,t=2,p=1$"
GOOD_PASSWORD = "correct horse battery staple"


def test_hash_round_trip_and_parameters() -> None:
    hashed = hash_password(GOOD_PASSWORD)
    assert hashed.startswith(PARAMS)
    assert verify_password(hashed, GOOD_PASSWORD)
    assert not needs_rehash(hashed)


def test_same_password_hashes_differ() -> None:
    assert hash_password(GOOD_PASSWORD) != hash_password(GOOD_PASSWORD)


def test_wrong_password_is_false() -> None:
    hashed = hash_password(GOOD_PASSWORD)
    assert not verify_password(hashed, GOOD_PASSWORD + "x")
    assert not verify_password(hashed, "")


@pytest.mark.parametrize(
    "bad_hash",
    ["", "not-a-hash", "$argon2id$v=19$m=19456,t=2,p=1$abc", "$argon2id$\u00e9", "\u00e9"],
)
def test_invalid_hash_is_false(bad_hash: str) -> None:
    assert not verify_password(bad_hash, GOOD_PASSWORD)


def test_unencodable_password_is_false_and_dummy_does_not_raise() -> None:
    lone_surrogate = "\ud800" + "a" * 12
    assert not verify_password(hash_password(GOOD_PASSWORD), lone_surrogate)
    assert not verify_password(passwords._DUMMY_HASH, lone_surrogate)
    verify_dummy(lone_surrogate)


def test_weaker_hash_needs_rehash() -> None:
    weak = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1).hash(GOOD_PASSWORD)
    assert verify_password(weak, GOOD_PASSWORD)
    assert needs_rehash(weak)


def test_dummy_hash_uses_current_parameters() -> None:
    assert passwords._DUMMY_HASH.startswith(PARAMS)
    assert not needs_rehash(passwords._DUMMY_HASH)
    verify_dummy(GOOD_PASSWORD)


@pytest.mark.parametrize("length", [12, 128])
def test_policy_accepts_length_boundaries(length: int) -> None:
    validate_password_policy("x7" * (length // 2))


@pytest.mark.parametrize("length", [0, 11, 129])
def test_policy_rejects_length_out_of_bounds(length: int) -> None:
    candidate = ("ab3" * 50)[:length]
    with pytest.raises(PasswordPolicyError) as exc_info:
        validate_password_policy(candidate)
    assert str(exc_info.value) == "password does not meet the password policy"


@pytest.mark.parametrize("common", ["password1234", "Password1234", "QWERTY123456"])
def test_policy_rejects_common_passwords_case_insensitive(common: str) -> None:
    with pytest.raises(PasswordPolicyError) as exc_info:
        validate_password_policy(common)
    assert common.lower() not in str(exc_info.value).lower()


def test_policy_rejects_password_that_is_not_utf8_encodable() -> None:
    with pytest.raises(PasswordPolicyError):
        validate_password_policy("\ud800" + "a" * 12)


def test_policy_error_is_value_error() -> None:
    assert issubclass(PasswordPolicyError, ValueError)


def test_configure_rejects_non_positive() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        configure_hashing_concurrency(0)


async def test_run_bounded_returns_result() -> None:
    configure_hashing_concurrency(2)
    assert await run_bounded(int, "42") == 42


async def test_run_bounded_raises_busy_when_saturated() -> None:
    configure_hashing_concurrency(1)
    started = threading.Event()
    gate = threading.Event()

    def blocker() -> bool:
        started.set()
        return gate.wait(5.0)

    first = asyncio.create_task(run_bounded(blocker))
    try:
        assert await asyncio.to_thread(started.wait, 2.0)
        with pytest.raises(HashingBusyError):
            await run_bounded(int, "1", timeout=0.05)
    finally:
        gate.set()
    assert await first
    assert await run_bounded(int, "1", timeout=0.5) == 1


async def test_cancelled_caller_keeps_slot_until_thread_ends() -> None:
    configure_hashing_concurrency(1)
    started = threading.Event()
    gate = threading.Event()

    def blocker() -> bool:
        started.set()
        return gate.wait(5.0)

    task = asyncio.create_task(run_bounded(blocker))
    try:
        assert await asyncio.to_thread(started.wait, 2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(HashingBusyError):
            await run_bounded(int, "1", timeout=0.05)
    finally:
        gate.set()
    assert await run_bounded(int, "1", timeout=2.0) == 1


def test_contended_run_bounded_works_across_event_loops() -> None:
    async def contend() -> list[None]:
        # More callers than any configured size, so the semaphore really waits.
        return await asyncio.gather(*(run_bounded(time.sleep, 0.01) for _ in range(4)))

    assert asyncio.run(contend()) == [None] * 4
    assert asyncio.run(contend()) == [None] * 4
