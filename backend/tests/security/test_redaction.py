import base64
import copy
import json
import time

import pytest

from agentops_server.security.redaction import (
    MARKER,
    RedactionConfig,
    redact,
    redact_text,
    truncate_json,
)

DASHES = "-" * 5


def _b64url(data: dict[str, str]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def _iban_check(country: str, bban: str) -> str:
    digits = "".join(str(int(c, 36)) for c in bban + country + "00")
    return f"{country}{98 - int(digits) % 97:02d}{bban}"


FAKE_JWT = (
    _b64url({"alg": "HS256", "typ": "JWT"}) + "." + _b64url({"sub": "fake"}) + ".fakeSignature0"
)
FAKE_PEM_BODY = "MIIEfakeFAKEfakeFAKEfakeFAKEfake\nMIIEfakeFAKEfakeFAKE"

# Obviously fake values that still satisfy each detector's format and checksum.
MUST_REDACT: list[tuple[str, str]] = [
    ("openai", "sk-FAKEfakeFAKEfake0123456789"),
    ("openai", "sk-proj-FAKEfakeFAKEfake0123456789_ab"),
    ("anthropic", "sk-ant-api03-FAKEfakeFAKEfake0123456789"),
    ("github", "ghp_FAKEfakeFAKEfake0123456789abcdefABCD"),
    ("github", "gho_FAKEfakeFAKEfake0123456789abcdefABCD"),
    ("github", "github_pat_11FAKEFAKE0123456789_fakefakefake"),
    ("aws", "AKIAIOSFODNN7EXAMPLE"),
    ("aws", "ASIAFAKEFAKEFAKE1234"),
    ("slack", "xoxb-123456789012-FAKEfakeFAKE"),
    ("stripe", "sk_live_FAKEfakeFAKEfake1234"),
    ("stripe", "rk_live_FAKEfakeFAKEfake1234"),
    ("stripe", "sk_test_FAKEfakeFAKEfake1234"),
    ("google", "AIza" + "FAKEfake_FAKE-fake0123456789abcdefg"),
    ("agentops", "aok_abcd1234_" + "0123456789abcdef" * 4),
    ("jwt", FAKE_JWT),
    ("iban", "GB82WEST12345698765432"),
    ("iban", "GB82 WEST 1234 5698 7654 32"),
    ("iban", _iban_check("FR", "20041010050500013M02606")),
    ("card", "4242424242424242"),
    ("card", "4242 4242 4242 4242"),
    ("card", "4242-4242-4242-4242"),
    ("card", "378282246310005"),
]

MUST_NOT_REDACT: list[str] = [
    "550e8400-e29b-41d4-a716-446655440000",
    "commit 9fceb02d0ae598e95dc970b74767f19372d61af8",
    "4242424242424241",
    "GB83WEST12345698765432",
    "The quick brown fox counts tokens with the tokenizer before lunch.",
    "the key is internationalization",
    "build id Zx9Qw3Er7Ty1Ui5Op2As8Df4Gh6Jk0L",
    "sk-short",
    "eyJub3QiOiJhIGp3dCJ9.eyJzdWIiOiJ4In0.abc",
    "Bearer short",
    "Meeting on 2024-01-15 at 10:30 in room 42",
]


@pytest.mark.parametrize(("cls", "secret"), MUST_REDACT)
def test_detector_redacts_only_the_span(cls: str, secret: str) -> None:
    text = f"before {secret} after"
    result = redact_text(text)
    assert result.value == f"before [REDACTED:{cls}] after"
    assert result.counts == {cls: 1}


@pytest.mark.parametrize("text", MUST_NOT_REDACT)
def test_must_not_redact(text: str) -> None:
    result = redact_text(text)
    assert result.value == text
    assert result.counts == {}


def test_bearer_keeps_scheme_and_is_case_insensitive() -> None:
    out = redact_text("authorization: bEaReR abcdefghijklmnop1234.x-y_z")
    assert out.value == "authorization: bEaReR [REDACTED:bearer]"


def test_bearer_with_jwt_is_counted_once_as_jwt() -> None:
    out = redact_text(f"Bearer {FAKE_JWT}")
    assert out.value == "Bearer [REDACTED:jwt]"
    assert out.counts == {"jwt": 1}


def test_pem_block_with_end_line() -> None:
    pem = (
        f"{DASHES}BEGIN RSA PRIVATE KEY{DASHES}\n{FAKE_PEM_BODY}\n"
        f"{DASHES}END RSA PRIVATE KEY{DASHES}"
    )
    out = redact_text(f"key:\n{pem}\ntrailing")
    assert out.value == "key:\n[REDACTED:private_key]\ntrailing"


def test_pgp_private_key_block_is_removed_whole() -> None:
    line2 = "MNOPQRSTUVwxyz0123456789FAKEfakeFAKEfake0123456789ab"
    pgp = (
        f"{DASHES}BEGIN PGP PRIVATE KEY BLOCK{DASHES}\n\nlQOYBF0FAKEfakeFAKEfakeIJKL\n{line2}\n"
        f"{DASHES}END PGP PRIVATE KEY BLOCK{DASHES}"
    )
    out = redact_text(f"{pgp}\nafter")
    assert out.value == "[REDACTED:private_key]\nafter"
    assert out.counts == {"private_key": 1}


def test_pgp_public_key_block_is_kept() -> None:
    text = f"{DASHES}BEGIN PGP PUBLIC KEY BLOCK{DASHES}\nmQENBFAKE\n"
    assert redact_text(text).value == text


def test_pem_without_end_line_is_removed_to_the_end() -> None:
    out = redact_text(f"x {DASHES}BEGIN OPENSSH PRIVATE KEY{DASHES}\n{FAKE_PEM_BODY}")
    assert out.value == "x [REDACTED:private_key]"


@pytest.mark.parametrize(
    "header", [b'{ "alg": "HS256" }', b'{\n  "alg": "HS256"\n}', b'{\t"alg":"none"}']
)
def test_jwt_with_whitespace_in_header(header: bytes) -> None:
    head = base64.urlsafe_b64encode(header).rstrip(b"=").decode()
    token = f"{head}.eyJzdWIiOiJhZG1pbiJ9.c2lnbmF0dXJlc2lnbmF0dXJlc2ln"
    assert redact_text(f"value {token}").value == "value [REDACTED:jwt]"


def test_card_inside_a_longer_number_run() -> None:
    out = redact_text("ids 100 4242 4242 4242 4242 7 and 12 4242-4242-4242-4242 end")
    assert out.value == "ids 100 [REDACTED:card] 7 and 12 [REDACTED:card] end"
    assert out.counts == {"card": 2}


def test_two_cards_in_one_run() -> None:
    out = redact_text("4242 4242 4242 4242 5555 5555 5555 4444")
    assert out.value == "[REDACTED:card] [REDACTED:card]"


def test_card_groups_split_by_double_separator_are_not_joined() -> None:
    text = "4242 4242  4242 4242"
    assert redact_text(text).value == text


def test_high_entropy_needs_secret_context() -> None:
    value = "Zx9Qw3Er7Ty1Ui5Op2As8Df4Gh6Jk0L"
    assert redact_text(f"my password is {value}").value == "my password is [REDACTED:high_entropy]"
    assert redact_text(f"credential={value}").counts == {"high_entropy": 1}
    far = f"secret {'.' * 40} {value}"
    assert redact_text(far).value == far


def test_low_entropy_with_context_is_kept() -> None:
    text = "token aaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert redact_text(text).value == text


def test_email_and_phone_only_when_enabled() -> None:
    text = "mail jane.doe@example.com or call +33612345678 or (555) 123-4567"
    assert redact_text(text).value == text
    on = RedactionConfig(redact_emails=True, redact_phones=True)
    out = redact_text(text, on)
    assert out.value == "mail [REDACTED:email] or call [REDACTED:phone] or [REDACTED:phone]"
    assert out.counts == {"email": 1, "phone": 2}


def test_short_digit_runs_are_not_phones() -> None:
    on = RedactionConfig(redact_phones=True)
    assert redact_text("order 12345 shipped", on).value == "order 12345 shipped"


@pytest.mark.parametrize(
    ("key", "cls"),
    [
        ("password", "password"),
        ("passwd", "passwd"),
        ("pwd", "pwd"),
        ("secret", "secret"),
        ("token", "token"),
        ("access_token", "access_token"),
        ("refreshToken", "refresh_token"),
        ("IDToken", "id_token"),
        ("api_key", "api_key"),
        ("apiKey", "api_key"),
        ("API_KEY", "api_key"),
        ("x-api-key", "api_key"),
        ("apikey", "apikey"),
        ("auth", "auth"),
        ("Authorization", "authorization"),
        ("cookie", "cookie"),
        ("Set-Cookie", "set_cookie"),
        ("session", "session"),
        ("user_session", "session"),
        ("github_token", "token"),
        ("authToken", "token"),
        ("PrivateKey", "private_key"),
        ("clientSecret", "client_secret"),
        ("iban", "iban"),
        ("card.number", "card_number"),
        ("cvv", "cvv"),
        ("ssn", "ssn"),
        ("passport", "passport"),
        ("user.password", "password"),
        ("db password", "password"),
        ("aws_secret_access_key", "secret"),
        ("SECRET_KEY", "secret"),
        ("secretKey", "secret"),
        ("password_hash", "password"),
        ("passwordConfirmation", "password"),
        ("session_id", "session"),
        ("refresh_token_value", "refresh_token"),
        ("token_count_total", "token"),
    ],
)
def test_sensitive_keys(key: str, cls: str) -> None:
    out = redact({key: "plain value"})
    assert out.value == {key: f"[REDACTED:{cls}]"}
    assert out.counts == {cls: 1}


@pytest.mark.parametrize(
    "key",
    [
        "gen_ai.usage.input_tokens",
        "max_tokens",
        "input_tokens",
        "token_count",
        "token_type",
        "access_token_usage",
        "tokenizer",
        "author",
        "passwordless",
        "keyboard",
    ],
)
def test_non_sensitive_keys(key: str) -> None:
    assert redact({key: 12}).value == {key: 12}


def test_sensitive_key_replaces_whole_value_of_any_type() -> None:
    value = {"password": {"nested": [1, 2]}, "token": None, "secret": 42}
    out = redact(value)
    assert out.value == {
        "password": "[REDACTED:password]",
        "token": "[REDACTED:token]",
        "secret": "[REDACTED:secret]",
    }


def test_tenant_can_deny_a_benign_suffix_key() -> None:
    config = RedactionConfig(extra_denied_keys=frozenset({"token_count"}))
    assert redact({"token_count": 3}, config).value == {"token_count": "[REDACTED:token_count]"}


def test_extra_denied_keys_are_normalised() -> None:
    config = RedactionConfig(extra_denied_keys=frozenset({"customerRef"}))
    out = redact({"customer_ref": "a", "x.customer-ref": "b", "customer": "c"}, config)
    assert out.value == {
        "customer_ref": "[REDACTED:customer_ref]",
        "x.customer-ref": "[REDACTED:customer_ref]",
        "customer": "c",
    }


def test_protected_allowlist_beats_extra_denied_keys() -> None:
    config = RedactionConfig(extra_denied_keys=frozenset({"usage", "input", "completion"}))
    value = {"gen_ai.usage.input_tokens": 1, "completion_tokens": 2, "max_tokens": 3}
    assert redact(value, config).value == value


def test_allowed_keys_skip_only_the_key_step() -> None:
    config = RedactionConfig(allowed_keys=frozenset({"csrfToken"}))
    value = {"csrf_token": "abc", "csrf.token": "sk-FAKEfakeFAKEfake0123456789", "token": "x"}
    out = redact(value, config)
    assert out.value == {
        "csrf_token": "abc",
        "csrf.token": "[REDACTED:openai]",
        "token": "[REDACTED:token]",
    }


def test_nested_dicts_lists_and_tuples() -> None:
    value = {
        "spans": [
            {"attributes": {"http": {"headers": {"Authorization": "Bearer x"}}}},
            ("text with AKIAIOSFODNN7EXAMPLE", 3.5, True, None),
        ]
    }
    out = redact(value)
    assert out.value == {
        "spans": [
            {"attributes": {"http": {"headers": {"Authorization": "[REDACTED:authorization]"}}}},
            ("text with [REDACTED:aws]", 3.5, True, None),
        ]
    }
    assert out.counts == {"authorization": 1, "aws": 1}


def test_json_in_string_is_redacted_recursively() -> None:
    inner = {"password": "hunter2", "list": ["sk-FAKEfakeFAKEfake0123456789"], "n": 1}
    out = redact({"body": json.dumps(inner), "arr": "[1, 2]", "num": "123"})
    assert isinstance(out.value, dict)
    assert json.loads(out.value["body"]) == {
        "password": "[REDACTED:password]",
        "list": ["[REDACTED:openai]"],
        "n": 1,
    }
    assert out.value["arr"] == "[1, 2]"
    assert out.value["num"] == "123"


def test_json_string_over_scan_limit_is_still_parsed() -> None:
    big = json.dumps({"password": "hunter2", "pad": "x" * 5000})
    out = redact({"body": big}, RedactionConfig(max_string_scan_bytes=4096))
    assert isinstance(out.value, dict)
    parsed = json.loads(out.value["body"])
    assert parsed["password"] == "[REDACTED:password]"
    assert "hunter2" not in out.value["body"]
    assert out.counts == {"password": 1, "unscanned": 1}


def test_invalid_json_string_is_still_scanned() -> None:
    out = redact({"body": '{"broken": "sk-FAKEfakeFAKEfake0123456789"'})
    assert out.value == {"body": '{"broken": "[REDACTED:openai]"'}


def test_deeply_nested_json_string_does_not_crash() -> None:
    out = redact("[" * 100_000)
    assert out.value == "[" * 100_000


def test_non_json_leaves_are_repr_then_scanned() -> None:
    class Holder:
        def __repr__(self) -> str:
            return "Holder(sk-FAKEfakeFAKEfake0123456789)"

    out = redact({"obj": Holder(), "raw": b"AKIAIOSFODNN7EXAMPLE"})
    assert out.value == {"obj": "Holder([REDACTED:openai])", "raw": "b'[REDACTED:aws]'"}


def test_depth_limit_replaces_subtree() -> None:
    value: object = "sk-FAKEfakeFAKEfake0123456789"
    for _ in range(10):
        value = {"a": value}
    out = redact(value, RedactionConfig(max_depth=5))
    node = out.value
    for _ in range(6):
        assert isinstance(node, dict)
        node = node["a"]
    assert node == "[REDACTED:depth]"
    assert out.counts == {"depth": 1}


def test_depth_limit_stops_self_reference() -> None:
    loop: list[object] = []
    loop.append(loop)
    out = redact(loop, RedactionConfig(max_depth=3))
    assert out.counts == {"depth": 1}


def test_scan_limit_replaces_unscanned_tail() -> None:
    config = RedactionConfig(max_string_scan_bytes=100)
    out = redact_text("a" * 100 + " sk-FAKEfakeFAKEfake0123456789", config)
    # The token-like run before the cut goes with the unscanned tail.
    assert out.value == "a" * 36 + "[REDACTED:unscanned]"
    assert out.counts == {"unscanned": 1}


@pytest.mark.parametrize(
    "secret",
    [
        "5555555555554444",
        "5555 5555 5555 4444",
        "AKIAIOSFODNN7EXAMPLE",
        "sk-proj-FAKEfakeFAKEfake0123456789_ab",
        "GB82 WEST 1234 5698 7654 32",
    ],
)
def test_secret_straddling_the_scan_cut_leaves_no_prefix(secret: str) -> None:
    config = RedactionConfig(max_string_scan_bytes=1000)
    for keep in range(1, len(secret)):
        text = "é" * 400 + " " * (200 - keep) + secret + " tail"
        out = redact_text(text, config)
        assert isinstance(out.value, str)
        assert out.value.endswith("[REDACTED:unscanned]")
        assert secret[:4] not in out.value
        assert out.value.startswith("é" * 400)


def test_scan_limit_cuts_on_character_boundary() -> None:
    config = RedactionConfig(max_string_scan_bytes=101)
    out = redact_text("é" * 60, config)
    assert out.value == "é" * 50 + "[REDACTED:unscanned]"


def test_scan_limit_exact_size_is_fully_scanned() -> None:
    config = RedactionConfig(max_string_scan_bytes=10)
    assert redact_text("a" * 10, config).value == "a" * 10


def test_input_is_not_mutated() -> None:
    value = {
        "password": "x",
        "items": ["sk-FAKEfakeFAKEfake0123456789", {"token": [1]}],
        "body": json.dumps({"secret": "y"}),
    }
    before = copy.deepcopy(value)
    out = redact(value)
    assert value == before
    assert out.value != value


def test_counts_aggregate_per_class() -> None:
    value = {
        "password": "x",
        "pwd": "y",
        "msg": "AKIAIOSFODNN7EXAMPLE and ASIAFAKEFAKEFAKE1234",
        "cards": ["4242424242424242", "card 378282246310005"],
    }
    assert redact(value).counts == {"password": 1, "pwd": 1, "aws": 2, "card": 2}


def test_truncate_small_value_is_unchanged() -> None:
    value = {"a": "short"}
    assert truncate_json(value) == (value, False)


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def test_truncate_dict_gets_marker_and_fits() -> None:
    value = {"a": "x" * 300_000, "b": 1, "c": "keep"}
    out, truncated = truncate_json(value)
    assert truncated
    assert isinstance(out, dict)
    assert out[MARKER] is True
    assert out["b"] == 1
    assert out["c"] == "keep"
    assert 0 < _size(out) <= 262_144
    assert _size(out) > 262_144 - 100
    assert value["a"] == "x" * 300_000


def test_truncate_non_dict_is_wrapped() -> None:
    out, truncated = truncate_json(["é" * 200_000], max_bytes=1000)
    assert truncated
    assert isinstance(out, dict)
    assert out[MARKER] is True
    assert isinstance(out["value"], list)
    assert _size(out) <= 1000


def test_truncate_never_leaves_a_dangling_high_surrogate() -> None:
    # Two separate code points, as produced by surrogatepass decoding.
    value = (chr(0xD83D) + chr(0xDE00)) * 20
    for max_bytes in range(40, 120):
        out, truncated = truncate_json(value, max_bytes=max_bytes)
        assert truncated
        assert isinstance(out, dict)
        text = out["value"]
        assert isinstance(text, str)
        assert not text or not 0xD800 <= ord(text[-1]) <= 0xDBFF


@pytest.mark.parametrize("max_bytes", [0, 10, 26])
def test_truncate_rejects_a_bound_below_the_marker(max_bytes: int) -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        truncate_json("x" * 100, max_bytes=max_bytes)


def test_truncate_bound_holds_at_the_marker_size() -> None:
    for max_bytes in range(27, 60):
        out, truncated = truncate_json({"k": "x" * 100}, max_bytes=max_bytes)
        assert truncated
        assert _size(out) <= max_bytes


def test_truncate_terminates_when_nothing_can_be_cut() -> None:
    value = {str(i): i for i in range(50_000)}
    assert truncate_json(value, max_bytes=1000) == ({MARKER: True}, True)


def test_secret_cut_by_truncation_is_redacted_first() -> None:
    secret = "sk-FAKEfakeFAKEfake0123456789abcdefABCDEF"
    value = {"a": "x" * (262_144 - 60) + " " + secret + " " + "y" * 5000}
    naive, _ = truncate_json(value)
    assert secret[:12] in json.dumps(naive)
    out, truncated = truncate_json(redact(value).value)
    assert truncated
    dumped = json.dumps(out)
    assert secret[:6] not in dumped
    assert "sk-" not in dumped


@pytest.mark.parametrize(
    ("fragment", "phones"),
    [
        ("a", False),
        ("sk-", False),
        ("sk-x ", False),
        ("eyJ", False),
        ("ew", False),
        ("aok_", False),
        ("4", False),
        ("AB12 ", False),
        ("1 ", False),
        ("12 ", False),
        ("1-", False),
        ("123 ", False),
        ("4242 ", False),
        ("1 ", True),
        ("1  ", True),
        ("123 ", True),
    ],
)
def test_performance_on_one_mib_strings(fragment: str, phones: bool) -> None:
    config = RedactionConfig(redact_phones=phones)

    def timed(size: int) -> float:
        text = fragment * (size // len(fragment))
        start = time.perf_counter()
        redact({"payload": text}, config)
        return time.perf_counter() - start

    small, big = timed(256 * 1024), timed(1024 * 1024)
    # Four times the input must cost about four times as much; a backtracking regex costs far
    # more. The ratio holds under coverage tracing, unlike a fixed time budget.
    assert big < 6 * small + 0.05
    assert big < 10.0


def test_truncate_performance_on_many_strings() -> None:
    value = {"items": [f"{i}-" + "z" * 200 for i in range(20_000)]}
    start = time.perf_counter()
    out, truncated = truncate_json(value)
    assert truncated
    assert _size(out) <= 262_144
    assert time.perf_counter() - start < 2.0
