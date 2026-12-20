"""Safe encoder, size cap and the redact then truncate order."""

import dataclasses
import json
import math
import time
import types
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Any, NamedTuple
from uuid import UUID

import pytest

from agentops import redaction
from agentops.serialize import (
    CYCLE,
    MAX_FIELD_BYTES,
    MAX_REPR_CHARS,
    TOO_DEEP,
    TRUNCATED,
    UNREPRESENTABLE,
    prepare,
    prepare_text,
    to_json,
)

OPENAI = "sk-" + "FAKEfakeFAKEfake0123456789abcdefABCDEF"


@dataclasses.dataclass
class Point:
    x: int
    tags: set[str]


class Model:
    def model_dump(self) -> dict[str, Any]:
        return {"a": (1, 2)}


class BrokenModel:
    def model_dump(self) -> dict[str, Any]:
        raise RuntimeError("no")

    def __repr__(self) -> str:
        return "BrokenModel()"


class BadRepr:
    def __repr__(self) -> str:
        raise RuntimeError("no repr")


class BadKey:
    def __str__(self) -> str:
        raise RuntimeError("no str")


class BadMapping(dict[str, int]):
    def items(self) -> Any:
        raise RuntimeError("no items")

    def __repr__(self) -> str:
        return "BadMapping"


def test_scalars_and_containers() -> None:
    moment = datetime(2026, 12, 3, 10, 15, tzinfo=timezone.utc)
    value = {
        1: (1, 2),
        "s": {3},
        "f": frozenset(),
        "d": moment,
        "day": date(2026, 1, 2),
        "u": UUID(int=1),
        "dec": Decimal("1.50"),
        "p": PurePosixPath("/data/x"),
        "b": True,
        "n": None,
    }
    assert to_json(value) == {
        "1": [1, 2],
        "s": [3],
        "f": [],
        "d": "2026-12-03T10:15:00+00:00",
        "day": "2026-01-02",
        "u": "00000000-0000-0000-0000-000000000001",
        "dec": "1.50",
        "p": "/data/x",
        "b": True,
        "n": None,
    }


def test_non_finite_floats_become_strings() -> None:
    assert to_json([math.nan, math.inf, -math.inf, 1.5]) == ["NaN", "Infinity", "-Infinity", 1.5]
    json.dumps(to_json({"x": math.nan}), allow_nan=False)


def test_bytes_become_a_short_marker() -> None:
    assert to_json(b"\x00" * 10_000) == "[agentops:bytes len=10000]"
    assert to_json(bytearray(3)) == "[agentops:bytes len=3]"
    assert to_json(memoryview(b"ab")) == "[agentops:bytes len=2]"


def test_dataclass_and_pydantic_like_objects_use_their_dict_form() -> None:
    assert to_json(Point(1, {"t"})) == {"x": 1, "tags": ["t"]}
    assert to_json(Model()) == {"a": [1, 2]}
    assert to_json(BrokenModel()) == "BrokenModel()"
    assert to_json(Point) == repr(Point)


def test_repr_fallback_is_truncated_and_safe() -> None:
    class Long:
        def __repr__(self) -> str:
            return "x" * 5000

    assert to_json(Long()) == "x" * MAX_REPR_CHARS + "..."
    assert to_json(BadRepr()) == UNREPRESENTABLE
    assert to_json({BadKey(): 1}) == {UNREPRESENTABLE: 1}
    assert to_json(BadMapping(a=1)) == "BadMapping"


def test_cycles_are_cut() -> None:
    loop: list[Any] = [1]
    loop.append(loop)
    d: dict[str, Any] = {}
    d["self"] = d
    assert to_json(loop) == [1, CYCLE]
    assert to_json(d) == {"self": CYCLE}
    shared = [1]
    assert to_json([shared, shared]) == [[1], [1]]


def test_depth_over_32_is_cut() -> None:
    value: Any = "leaf"
    for _ in range(40):
        value = [value]
    out = to_json(value)
    for _ in range(32):
        out = out[0]
    assert out == TOO_DEEP


def test_huge_payload_is_replaced_by_a_marker_with_a_preview() -> None:
    out = prepare({"text": "x" * (MAX_FIELD_BYTES + 10)}, redact=True)
    assert out[TRUNCATED] is True
    assert out["preview"].startswith('{"text":"xxx')
    assert len(out["preview"]) == 4096
    assert prepare("y" * 1000, redact=True) == "y" * 1000


def test_redaction_runs_before_truncation() -> None:
    value = {"a": "x" * 4000 + " " + OPENAI + " " + "y" * MAX_FIELD_BYTES}
    out = prepare(value, redact=True)
    assert out[TRUNCATED] is True
    assert "sk-" not in out["preview"]
    assert "[REDACTED:openai]" in out["preview"]
    raw = prepare(value, redact=False)
    assert OPENAI[:10] in raw["preview"]


def test_prepare_redacts_keys_and_values_and_never_mutates() -> None:
    value = {"Authorization": "Bearer abc", "body": json.dumps({"password": "p"}), "v": OPENAI}
    before = json.dumps(value)
    assert prepare(value, redact=True) == {
        "Authorization": "[REDACTED:authorization]",
        "body": json.dumps({"password": "[REDACTED:password]"}),
        "v": "[REDACTED:openai]",
    }
    assert json.dumps(value) == before


def test_prepare_text_redacts_and_caps() -> None:
    assert prepare_text(f"key {OPENAI}", redact=True) == "key [REDACTED:openai]"
    assert prepare_text(OPENAI, redact=False) == OPENAI
    long = "é" * MAX_FIELD_BYTES
    out = prepare_text(long, redact=False)
    assert len(out.encode()) <= MAX_FIELD_BYTES
    assert out == "é" * (MAX_FIELD_BYTES // 2)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("token " + "Zx9Qw3Er7Ty1Ui5Op2As8Df4Gh6Jk0L", "token [REDACTED:high_entropy]"),
        ("4242 4242 4242 4242", "[REDACTED:card]"),
        ("GB82WEST12345698765432", "[REDACTED:iban]"),
        ("4242424242424241", "4242424242424241"),
        ("GB82 WEST 1234 5698 7654 32", "[REDACTED:iban]"),
        ("auth: Bearer abcdefghijklmnop1234", "auth: Bearer [REDACTED:bearer]"),
        ("eyJub3QiOiJhIGp3dCJ9.eyJzdWIiOiJ4In0.abc", "eyJub3QiOiJhIGp3dCJ9.eyJzdWIiOiJ4In0.abc"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig", "[REDACTED:jwt]"),
        ("eyJx.abc.def", "eyJx.abc.def"),
    ],
)
def test_vendored_detectors(text: str, expected: str) -> None:
    assert redaction.redact_text(text) == expected


def test_vendored_keys() -> None:
    value = {"apiKey": 1, "token_count": 2, "gen_ai.usage.input_tokens": 3, "max_tokens": 4}
    assert redaction.redact(value) == {
        "apiKey": "[REDACTED:api_key]",
        "token_count": 2,
        "gen_ai.usage.input_tokens": 3,
        "max_tokens": 4,
    }


def test_vendored_walk_limits() -> None:
    deep: Any = "v"
    for _ in range(40):
        deep = {"a": deep}
    assert "[REDACTED:depth]" in json.dumps(redaction.redact(deep))
    assert redaction.redact(("x", 1, None)) == ("x", 1, None)
    assert redaction.redact(b"raw") == "b'raw'"
    assert redaction.redact("[" * 1000) == "[" * 1000
    big = "a" * redaction.MAX_STRING_SCAN_BYTES + " tail"
    assert redaction.redact_text(big).endswith("[REDACTED:unscanned]")
    accented = "a" + "é" * (redaction.MAX_STRING_SCAN_BYTES // 2)
    assert redaction.redact_text(accented).endswith("[REDACTED:unscanned]")


@pytest.mark.parametrize("fragment", ["a", "sk-", "eyJ", "aok_", "4", "1 ", "12 ", "123 ", "4242 "])
def test_vendored_detectors_stay_linear_on_one_mib(fragment: str) -> None:
    def timed(size: int) -> float:
        text = fragment * (size // len(fragment))
        start = time.perf_counter()
        redaction.redact({"payload": text})
        return time.perf_counter() - start

    small, big = timed(256 * 1024), timed(1024 * 1024)
    # Same bound as the server test: a backtracking pattern costs far more than four times.
    assert big < 6 * small + 0.05
    assert big < 10.0


STRIPE = "sk_" + "live_FAKEfakeFAKEfake0123"


def _server_safe(value: object) -> None:
    """What the server and httpx require: strict UTF-8 JSON with no NaN."""
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode()


def test_lone_surrogates_are_replaced_in_keys_and_values() -> None:
    out = prepare({"file": "caf\udce9", "k\ud800": ["\udfff"]}, redact=True)
    _server_safe(out)
    assert out == {"file": "caf\ufffd", "k\ufffd": ["\ufffd"]}
    nested = prepare(json.dumps({"a": "\ud800"}, ensure_ascii=True), redact=True)
    _server_safe(nested)


def test_secret_dict_keys_are_redacted() -> None:
    out = prepare({STRIPE: 1, "[REDACTED:stripe]": 2, "body": json.dumps({STRIPE: 3})}, True)
    assert STRIPE not in json.dumps(out)
    assert sorted(out.values(), key=str) == [1, 2, json.dumps({"[REDACTED:stripe]": 3})]
    assert prepare({STRIPE: 1}, redact=False) == {STRIPE: 1}


def test_repr_secret_straddling_the_cut_is_redacted() -> None:
    class Conn:
        def __repr__(self) -> str:
            pad = "x" * (MAX_REPR_CHARS - 20)
            return pad + " token=" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"

    out = prepare({"conn": Conn()}, redact=True)
    assert "ghp_" not in json.dumps(out)


class Creds(NamedTuple):
    user: str
    password: str


def test_namedtuple_and_namespace_fields_go_through_key_redaction() -> None:
    creds = Creds("bob", "hunter2-correct-horse")
    space = types.SimpleNamespace(user="bob", password="hunter2-correct-horse")
    assert prepare({"c": creds, "s": space}, redact=True) == {
        "c": {"user": "bob", "password": "[REDACTED:password]"},
        "s": {"user": "bob", "password": "[REDACTED:password]"},
    }


class BadIter(list[int]):
    def __iter__(self) -> Any:
        raise RuntimeError("boom iter")


class BadGetattr:
    def __getattr__(self, name: str) -> Any:
        raise RuntimeError("boom getattr")

    def __repr__(self) -> str:
        return "BadGetattr()"


class EqFloat(float):
    def __eq__(self, other: object) -> bool:
        return False

    __hash__ = None  # type: ignore[assignment]


@dataclasses.dataclass
class BadField:
    x: int

    def __getattribute__(self, name: str) -> Any:
        if name == "x":
            raise RuntimeError("boom field")
        return object.__getattribute__(self, name)

    def __repr__(self) -> str:
        return "BadField()"


def test_hostile_values_only_lose_their_own_field() -> None:
    value = {
        "big": 10**5000,
        "iter": BadIter([1]),
        "getattr": BadGetattr(),
        "float": EqFloat(1.5),
        "field": BadField(1),
        "ok": 1,
    }
    out = prepare(value, redact=True)
    _server_safe(out)
    assert out["ok"] == 1
    assert out["float"] == 1.5
    assert out["getattr"] == "BadGetattr()"
    assert out["field"] == "BadField()"
    assert isinstance(out["big"], str)
    assert isinstance(out["iter"], str)


def test_prepare_never_raises() -> None:
    class Evil(str):
        def lstrip(self, chars: Any = None) -> str:
            raise RuntimeError("evil")

    assert prepare(Evil("x"), redact=True) is not None


def test_shared_sublists_are_bounded() -> None:
    shared: Any = []
    for _ in range(30):
        shared = [shared, shared]
    start = time.perf_counter()
    out = prepare(shared, redact=True)
    assert time.perf_counter() - start < 5
    assert out[TRUNCATED] is True


def test_size_counts_fixed_point_floats_like_the_server() -> None:
    out = prepare({"v": [1e-300] * 1000}, redact=True)
    assert out[TRUNCATED] is True
    assert prepare({"v": [0.5] * 1000}, redact=True) == {"v": [0.5] * 1000}


def test_plain_text_skips_the_detectors_and_keys_are_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class Counting:
        def __init__(self, pattern: Any) -> None:
            self.pattern = pattern

        def search(self, *args: Any) -> Any:
            calls.append(self.pattern.pattern)
            return self.pattern.search(*args)

    counted = tuple(
        dataclasses.replace(d, pattern=Counting(d.pattern))  # type: ignore[arg-type]
        for d in redaction.DETECTORS
    )
    monkeypatch.setattr(redaction, "DETECTORS", counted)
    prepare({"prompt": "hello world " * 20, "k": "v", "n": 1}, redact=True)
    assert calls == []
    assert "[REDACTED:openai]" in redaction.redact_text("hello world " * 20 + OPENAI)
    assert calls
    redaction.classify("session_id")
    assert redaction.classify.cache_info().hits + redaction.classify.cache_info().currsize > 0
