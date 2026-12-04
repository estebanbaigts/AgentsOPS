import base64
import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest

from agentops_server.security.tokens import (
    AccessTokenClaims,
    InvalidTokenError,
    decode_access_token,
    hash_opaque_token,
    issue_access_token,
    new_opaque_token,
)

SECRET = b"s" * 32
OTHER_SECRET = b"o" * 32
NOW = 1_700_000_000
SUB = UUID("0189abcd-0000-7000-8000-0000000000ef")
TID = UUID("01890000-0000-7000-8000-000000000002")


def _payload(**overrides: object) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "sub": str(SUB),
        "tid": str(TID),
        "tv": 3,
        "jti": "abc",
        "iat": NOW,
        "exp": NOW + 900,
    }
    payload.update(overrides)
    return payload


def _b64(data: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def test_round_trip() -> None:
    token = issue_access_token(SECRET, SUB, TID, 3, now=NOW)
    claims = decode_access_token(SECRET, token, now=NOW)
    assert claims == AccessTokenClaims(
        sub=SUB, tid=TID, tv=3, jti=claims.jti, iat=NOW, exp=NOW + 900
    )
    assert len(claims.jti) >= 20


def test_jti_is_unique() -> None:
    first = decode_access_token(SECRET, issue_access_token(SECRET, SUB, TID, 0, now=NOW), now=NOW)
    second = decode_access_token(SECRET, issue_access_token(SECRET, SUB, TID, 0, now=NOW), now=NOW)
    assert first.jti != second.jti


def test_header_is_hs256() -> None:
    token = issue_access_token(SECRET, SUB, TID, 0, now=NOW)
    assert jwt.get_unverified_header(token)["alg"] == "HS256"


def test_expiry_boundary() -> None:
    token = issue_access_token(SECRET, SUB, TID, 0, ttl_seconds=60, now=NOW)
    decode_access_token(SECRET, token, now=NOW + 59)
    with pytest.raises(InvalidTokenError):
        decode_access_token(SECRET, token, now=NOW + 60)


def test_expired_with_real_clock() -> None:
    token = issue_access_token(SECRET, SUB, TID, 0, now=NOW)
    with pytest.raises(InvalidTokenError):
        decode_access_token(SECRET, token)


def test_wrong_secret_rejected() -> None:
    token = issue_access_token(SECRET, SUB, TID, 0, now=NOW)
    with pytest.raises(InvalidTokenError):
        decode_access_token(OTHER_SECRET, token, now=NOW)


def test_tampered_payload_rejected() -> None:
    token = issue_access_token(SECRET, SUB, TID, 0, now=NOW)
    header, _, signature = token.split(".")
    forged = f"{header}.{_b64(_payload(tv=99))}.{signature}"
    with pytest.raises(InvalidTokenError):
        decode_access_token(SECRET, forged, now=NOW)


def test_tampered_signature_rejected() -> None:
    token = issue_access_token(SECRET, SUB, TID, 0, now=NOW)
    header, payload, signature = token.split(".")
    flipped = ("B" if signature[5] == "A" else "A").join([signature[:5], signature[6:]])
    with pytest.raises(InvalidTokenError):
        decode_access_token(SECRET, f"{header}.{payload}.{flipped}", now=NOW)


def test_alg_none_rejected() -> None:
    token = f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(_payload())}."
    with pytest.raises(InvalidTokenError):
        decode_access_token(SECRET, token, now=NOW)


@pytest.mark.filterwarnings("ignore::jwt.warnings.InsecureKeyLengthWarning")
def test_hs512_rejected() -> None:
    token = jwt.encode(_payload(), SECRET, algorithm="HS512")
    with pytest.raises(InvalidTokenError):
        decode_access_token(SECRET, token, now=NOW)


@pytest.mark.parametrize("claim", ["sub", "tid", "tv", "jti", "iat", "exp"])
def test_missing_claim_rejected(claim: str) -> None:
    payload = _payload()
    del payload[claim]
    token = jwt.encode(payload, SECRET, algorithm="HS256")
    with pytest.raises(InvalidTokenError):
        decode_access_token(SECRET, token, now=NOW)


@pytest.mark.parametrize(
    "overrides",
    [
        {"sub": "not-a-uuid"},
        {"tid": "not-a-uuid"},
        {"sub": str(SUB).upper()},
        {"sub": SUB.hex},
        {"tid": "{" + str(TID) + "}"},
        {"tv": "3"},
        {"tv": True},
        {"exp": float(NOW + 900)},
        {"iat": "now"},
        {"jti": ""},
    ],
)
def test_malformed_claims_rejected(overrides: dict[str, object]) -> None:
    token = jwt.encode(_payload(**overrides), SECRET, algorithm="HS256")
    with pytest.raises(InvalidTokenError):
        decode_access_token(SECRET, token, now=NOW)


@pytest.mark.parametrize("garbage", ["", "abc", "a.b.c", "a.b"])
def test_garbage_rejected(garbage: str) -> None:
    with pytest.raises(InvalidTokenError):
        decode_access_token(SECRET, garbage, now=NOW)


def test_error_message_is_generic() -> None:
    token = issue_access_token(SECRET, SUB, TID, 0, now=NOW)
    with pytest.raises(InvalidTokenError) as exc_info:
        decode_access_token(OTHER_SECRET, token, now=NOW)
    assert str(exc_info.value) == "invalid access token"
    assert exc_info.value.__cause__ is None


@pytest.mark.filterwarnings("ignore::jwt.warnings.InsecureKeyLengthWarning")
def test_short_secret_rejected() -> None:
    short = b"s" * 31
    with pytest.raises(ValueError, match="32 bytes"):
        issue_access_token(short, SUB, TID, 0, now=NOW)
    token = jwt.encode(_payload(), short, algorithm="HS256")
    with pytest.raises(ValueError, match="32 bytes"):
        decode_access_token(short, token, now=NOW)


def test_opaque_token_and_hash() -> None:
    token = new_opaque_token()
    assert len(base64.urlsafe_b64decode(token + "=")) == 32
    assert token != new_opaque_token()
    digest = hash_opaque_token(token)
    assert digest == hashlib.sha256(token.encode()).digest()
    assert hash_opaque_token(token + "x") != digest


def test_uuid4_round_trip() -> None:
    sub, tid = uuid4(), uuid4()
    claims = decode_access_token(SECRET, issue_access_token(SECRET, sub, tid, 7, now=NOW), now=NOW)
    assert (claims.sub, claims.tid, claims.tv) == (sub, tid, 7)
