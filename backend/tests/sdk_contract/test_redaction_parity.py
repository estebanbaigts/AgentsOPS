"""The SDK's vendored redaction classifies the server corpus exactly like the server defaults."""

import json
from typing import Any

import pytest

from agentops_server.security.redaction import detectors, engine, keys, redact, redact_text
from tests.sdk_contract.conftest import load_sdk
from tests.security import test_redaction as corpus

sdk = load_sdk("agentops.redaction")

# Detectors whose pattern text differs on purpose, with the reason.
INTENTIONAL_PATTERN_DIFFERENCES = {
    # Possessive quantifiers need Python 3.11; the greedy form finds the same runs on 3.10.
    "card": "possessive quantifiers",
}
# Server only rules, absent from the SDK on purpose: the tenant's extra denied keys, allowed
# keys and the email and phone opt ins. The SDK applies the DEFAULT configuration only.


def _cases(test: object) -> Any:
    """The case list of a parametrized server test, so new server cases join automatically."""
    return getattr(test, "pytestmark")[0].args[1]  # noqa: B009


SENSITIVE_KEYS: list[tuple[str, str]] = _cases(corpus.test_sensitive_keys)
NON_SENSITIVE_KEYS: list[str] = _cases(corpus.test_non_sensitive_keys)
DASHES = corpus.DASHES
EXTRA_TEXTS = [
    "authorization: bEaReR abcdefghijklmnop1234.x-y_z",
    f"Bearer {corpus.FAKE_JWT}",
    f"{DASHES}BEGIN RSA PRIVATE KEY{DASHES}\n{corpus.FAKE_PEM_BODY}\n{DASHES}END RSA PRIVATE KEY"
    f"{DASHES}\ntrailing",
    f"x {DASHES}BEGIN OPENSSH PRIVATE KEY{DASHES}\n{corpus.FAKE_PEM_BODY}",
    f"{DASHES}BEGIN PGP PUBLIC KEY BLOCK{DASHES}\nmQENBFAKE\n",
    "ids 100 4242 4242 4242 4242 7 and 12 4242-4242-4242-4242 end",
    "4242 4242 4242 4242 5555 5555 5555 4444",
    "4242 4242  4242 4242",
    "my password is Zx9Qw3Er7Ty1Ui5Op2As8Df4Gh6Jk0L",
    "credential=Zx9Qw3Er7Ty1Ui5Op2As8Df4Gh6Jk0L",
    f"secret {'.' * 40} Zx9Qw3Er7Ty1Ui5Op2As8Df4Gh6Jk0L",
    "token aaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "mail jane.doe@example.com or call +33612345678 or (555) 123-4567",
    "order 12345 shipped",
    "é" * 400 + " " * 190 + "5555 5555 5555 4444 tail",
]


def test_rule_tables_match_the_server() -> None:
    assert sdk.BUILTIN_DENIED == keys.BUILTIN_DENIED
    assert sdk._BENIGN_SUFFIXES == keys._BENIGN_SUFFIXES
    for name in ("_CONTEXT_WORDS", "_CONTEXT_CHARS", "_MIN_ENTROPY", "_CUT_TOKEN_CHARS"):
        assert getattr(sdk, name) == getattr(detectors, name), name
    assert sdk._CUT_TOKEN.pattern == detectors._CUT_TOKEN.pattern
    assert engine.DEFAULT.max_string_scan_bytes == sdk.MAX_STRING_SCAN_BYTES
    assert engine.DEFAULT.max_depth == sdk.MAX_DEPTH
    server = {d.cls: d.pattern.pattern for d in (*detectors.ALWAYS, detectors.ENTROPY)}
    client = {d.cls: d.pattern.pattern for d in sdk.DETECTORS}
    assert list(client) == list(server)
    differing = {cls for cls in server if server[cls] != client[cls]}
    assert differing == set(INTENTIONAL_PATTERN_DIFFERENCES)


@pytest.mark.parametrize(("cls", "secret"), corpus.MUST_REDACT)
def test_must_redact_corpus(cls: str, secret: str) -> None:
    text = f"before {secret} after"
    assert sdk.redact_text(text) == redact_text(text).value == f"before [REDACTED:{cls}] after"


@pytest.mark.parametrize("text", corpus.MUST_NOT_REDACT)
def test_must_not_redact_corpus(text: str) -> None:
    assert sdk.redact_text(text) == redact_text(text).value == text


@pytest.mark.parametrize("text", EXTRA_TEXTS)
def test_other_server_cases_match(text: str) -> None:
    assert sdk.redact_text(text) == redact_text(text).value


@pytest.mark.parametrize(("key", "cls"), SENSITIVE_KEYS)
def test_sensitive_keys_match(key: str, cls: str) -> None:
    value = {key: "plain value"}
    assert sdk.redact(value) == redact(value).value == {key: f"[REDACTED:{cls}]"}


@pytest.mark.parametrize("key", NON_SENSITIVE_KEYS)
def test_non_sensitive_keys_match(key: str) -> None:
    assert sdk.redact({key: 12}) == redact({key: 12}).value == {key: 12}


def test_nested_values_match() -> None:
    openai = "sk-" + "FAKEfakeFAKEfake0123456789"
    value: dict[str, Any] = {
        "spans": [
            {"attributes": {"http": {"headers": {"Authorization": "Bearer x"}}}},
            ["text with AKIA" + "IOSFODNN7EXAMPLE", 3.5, True, None],
        ],
        "body": json.dumps({"password": "hunter2", "list": [openai], "n": 1}),
        "broken": '{"broken": "' + openai + '"',
        "arr": "[1, 2]",
        "deep": {"a": {"b": {"c": [openai]}}},
    }
    deep: object = openai
    for _ in range(40):
        deep = {"a": deep}
    value["too_deep"] = deep
    assert sdk.redact(value) == redact(value).value


def test_secret_keys_are_an_intentional_difference() -> None:
    """The server refuses a secret in a key (require_plain), so the SDK redacts the key itself."""
    stripe = "sk_" + "live_FAKEfakeFAKEfake0123"
    assert redact({stripe: 1}).value == {stripe: 1}
    assert sdk.redact({stripe: 1, "body": json.dumps({stripe: 2})}) == {
        "[REDACTED:stripe]": 1,
        "body": json.dumps({"[REDACTED:stripe]": 2}),
    }
