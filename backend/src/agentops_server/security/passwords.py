"""Argon2id password hashing, password policy and bounded hashing concurrency."""

import asyncio
import weakref
from collections.abc import Callable
from typing import Final

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError

TIME_COST: Final = 2
MEMORY_COST_KIB: Final = 19456
PARALLELISM: Final = 1
MIN_PASSWORD_LENGTH: Final = 12
MAX_PASSWORD_LENGTH: Final = 128
DEFAULT_BUSY_TIMEOUT_SECONDS: Final = 2.0

_hasher = PasswordHasher(
    time_cost=TIME_COST,
    memory_cost=MEMORY_COST_KIB,
    parallelism=PARALLELISM,
    type=Type.ID,
)

# Hash of a throwaway password with the parameters above, so unknown users cost one real verify.
_DUMMY_HASH: Final = (
    "$argon2id$v=19$m=19456,t=2,p=1$T08w6ct1OKjW45akjUqLrg"
    "$QPvGdb4QuOhktgsY8jYRV1EqjXLpv6dwfBPM9alxHH0"
)

_COMMON_PASSWORDS: Final = frozenset(
    {
        "123456789012",
        "1234567890123",
        "12345678910111",
        "111111111111",
        "000000000000",
        "aaaaaaaaaaaa",
        "abcdefghijkl",
        "abc123456789",
        "password1234",
        "password12345",
        "passwordpassword",
        "qwerty123456",
        "qwertyuiop12",
        "qwertyuiopasdf",
        "1q2w3e4r5t6y",
        "1qaz2wsx3edc",
        "iloveyou1234",
        "letmein12345",
        "welcome12345",
        "changeme1234",
        "administrator",
    }
)


class PasswordPolicyError(ValueError):
    """The password does not satisfy the password policy."""


class HashingBusyError(Exception):
    """No password hashing slot became free in time."""


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    # ValueError covers UnicodeEncodeError from a non ASCII hash or an unencodable password.
    except (VerificationError, InvalidHashError, ValueError):
        return False


def needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


def verify_dummy(password: str) -> None:
    verify_password(_DUMMY_HASH, password)


def validate_password_policy(password: str) -> None:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError("password does not meet the password policy")
    if password.lower() in _COMMON_PASSWORDS:
        raise PasswordPolicyError("password does not meet the password policy")
    try:
        password.encode()
    except UnicodeEncodeError:
        raise PasswordPolicyError("password does not meet the password policy") from None


_concurrency = 1
# A semaphore binds to the first loop that waits on it, so each running loop gets its own.
_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def configure_hashing_concurrency(n: int) -> None:
    global _concurrency  # noqa: PLW0603
    if n < 1:
        raise ValueError("hashing concurrency must be at least 1")
    _concurrency = n
    _semaphores.clear()


def _loop_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _semaphores.get(loop)
    if semaphore is None:
        semaphore = _semaphores[loop] = asyncio.Semaphore(_concurrency)
    return semaphore


async def run_bounded[*Ts, T](
    fn: Callable[[*Ts], T],
    *args: *Ts,
    timeout: float = DEFAULT_BUSY_TIMEOUT_SECONDS,  # noqa: ASYNC109
) -> T:
    semaphore = _loop_semaphore()
    try:
        async with asyncio.timeout(timeout):
            await semaphore.acquire()
    except TimeoutError:
        raise HashingBusyError("password hashing is busy") from None
    try:
        future = asyncio.get_running_loop().run_in_executor(None, fn, *args)
    except BaseException:
        semaphore.release()
        raise
    # Release when the thread ends, not when the caller is cancelled, so memory stays bounded.
    future.add_done_callback(lambda _: semaphore.release())
    return await asyncio.shield(future)
