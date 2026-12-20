"""Client side redaction: the server DEFAULT rules, vendored with no server import.

Copied from agentops_server.security.redaction (keys.py, detectors.py, engine.py) with the
default configuration only: built in key denylist, credential detectors, no email or phone
detection. backend/tests/sdk_contract/test_redaction_parity.py keeps the two in sync.
"""

import base64
import functools
import json
import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from itertools import accumulate

Span = tuple[int, int]
Confirm = Callable[[str, re.Match[str]], list[Span]]

MAX_DEPTH = 32
MAX_STRING_SCAN_BYTES = 1024 * 1024

# Key names (keys.py).

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SEPARATORS = re.compile(r"[_\-. ]+")

BUILTIN_DENIED: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "api_key",
    "apikey",
    "auth",
    "authorization",
    "cookie",
    "set_cookie",
    "session",
    "private_key",
    "client_secret",
    "iban",
    "card_number",
    "cvv",
    "ssn",
    "passport",
)

# A denied word followed only by one of these names a metric about the secret, not the secret.
_BENIGN_SUFFIXES = frozenset({"count", "type", "usage"})


def segments(key: str) -> tuple[str, ...]:
    return tuple(s for s in _SEPARATORS.split(_CAMEL.sub("_", key).lower()) if s)


_DENIED: tuple[tuple[str, ...], ...] = tuple(
    sorted({segments(e) for e in BUILTIN_DENIED}, key=lambda e: (-len(e), e))
)


def _is_protected(norm: str) -> bool:
    return norm.startswith("gen_ai_usage") or norm.endswith("_tokens") or norm == "max_tokens"


def _benign(rest: tuple[str, ...]) -> bool:
    return len(rest) == 1 and rest[0] in _BENIGN_SUFFIXES


@functools.lru_cache(maxsize=4096)
def classify(key: str) -> str | None:
    """Return the matched denylist class for a sensitive key, or None."""
    segs = segments(key)
    if _is_protected("_".join(segs)):
        return None
    hits = [
        (len(entry), i, entry)
        for entry in _DENIED
        for i in range(len(segs) - len(entry) + 1)
        if segs[i : i + len(entry)] == entry and not _benign(segs[i + len(entry) :])
    ]
    return "_".join(max(hits)[2]) if hits else None


# Value detectors (detectors.py).

_CONTEXT_WORDS = ("password", "secret", "token", "key", "credential")
_CONTEXT_CHARS = 30
_MIN_ENTROPY = 4.0
_CARD_SEPARATOR = re.compile(r"[ \-]")
_NO_CARD_SEPARATOR = str.maketrans("", "", " -")
_LUHN_DOUBLED = str.maketrans("0123456789", "0246813579")
_CUT_TOKEN = re.compile(r"[A-Za-z0-9+/=_.\- ]{1,64}\Z")
_CUT_TOKEN_CHARS = 64
# No detector matches fewer chars: the shortest is a 13 digit card number.
_MIN_MATCH = 13
# A cheap superset of DETECTORS: text with none of these cannot match any of them.
_HINTS = ("BEGIN ", "sk-", "gh", "AKIA", "ASIA", "xox", "k_live_", "sk_test_", "AIza", "aok_")
_HINT_PATTERNS = tuple(
    re.compile(p)
    for p in (
        r"(?<![A-Za-z0-9_\-])e[wy][A-Za-z0-9_\-]+\.",
        r"[A-Z]{2}[0-9]{2}[A-Z0-9 ]{11}",
        r"[0-9][0-9 \-]{11,}[0-9]",
        r"[A-Za-z0-9+/_]{20}",
    )
)


@dataclass(frozen=True)
class Detector:
    cls: str
    pattern: re.Pattern[str]
    confirm: Confirm | None = None


def tag(cls: str) -> str:
    return f"[REDACTED:{cls}]"


def _group_v(_text: str, m: re.Match[str]) -> list[Span]:
    return [m.span("v")]


def _jwt(_text: str, m: re.Match[str]) -> list[Span]:
    head = m.group().split(".", 1)[0]
    try:
        header = json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4)))
    except (ValueError, RecursionError):
        return []
    return [m.span()] if isinstance(header, dict) and "alg" in header else []


_IBAN_DIGITS = str.maketrans({c: str(int(c, 36)) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"})


def _mod97(rem: int, chars: str) -> int:
    digits = chars.translate(_IBAN_DIGITS)
    return int((rem * 10 ** len(digits) + int(digits)) % 97)


def _iban(_text: str, m: re.Match[str]) -> list[Span]:
    groups = m.group().split(" ")
    head = groups[0]
    if len(head) != 4:
        ok = 15 <= len(head) <= 34 and _mod97(_mod97(0, head[4:]), head[:4]) == 1
        return [(m.start(), m.start() + len(head))] if ok else []
    best: list[Span] = []
    rem, length, end = 0, 4, 4
    for g in groups[1:]:
        if not 1 <= len(g) <= 4:
            break
        rem, length, end = _mod97(rem, g), length + len(g), end + 1 + len(g)
        if 15 <= length <= 34 and _mod97(rem, head) == 1:
            best = [(m.start(), m.start() + end)]
        if len(g) < 4:
            break
    return best


def _cards(_text: str, m: re.Match[str]) -> list[Span]:
    run = m.group()
    lens = [len(g) for g in _CARD_SEPARATOR.split(run)]
    digits = run.translate(_NO_CARD_SEPARATOR)
    plain = list(map(int, digits))
    doubled = list(map(int, digits.translate(_LUHN_DOUBLED)))
    even, odd = plain[:], plain[:]
    even[0::2] = doubled[0::2]
    odd[1::2] = doubled[1::2]
    sums = (list(accumulate(even, initial=0)), list(accumulate(odd, initial=0)))
    ends = list(accumulate(lens))
    spans: list[Span] = []
    i = 0
    while i < len(lens):
        s = ends[i] - lens[i]
        j = i
        while j < len(lens) and ends[j] - s <= 19:
            j += 1
        i += 1
        for k in range(j - 1, i - 2, -1):
            e = ends[k]
            if e - s < 13:
                break
            acc = sums[e % 2]
            if (acc[e] - acc[s]) % 10 == 0:
                spans.append((m.start() + s + i - 1, m.start() + e + k))
                i = k + 1
                break
    return spans


def _entropy(text: str, m: re.Match[str]) -> list[Span]:
    context = text[max(0, m.start() - _CONTEXT_CHARS) : m.start()].lower()
    if not any(w in context for w in _CONTEXT_WORDS):
        return []
    s = m.group()
    bits = -sum(n / len(s) * math.log2(n / len(s)) for n in Counter(s).values())
    return [m.span()] if bits >= _MIN_ENTROPY else []


_WORD = r"[A-Za-z0-9_\-]"

DETECTORS: tuple[Detector, ...] = (
    Detector(
        "private_key",
        re.compile(
            r"(?s)-{5}BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-{5}"
            r".*?(?:-{5}END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-{5}|\Z)"
        ),
    ),
    Detector("jwt", re.compile(rf"(?<!{_WORD})e[wy]{_WORD}+\.{_WORD}+\.{_WORD}*"), _jwt),
    Detector("anthropic", re.compile(rf"(?<!{_WORD})sk-ant-{_WORD}{{20,}}")),
    Detector("openai", re.compile(rf"(?<!{_WORD})sk-{_WORD}{{20,}}")),
    Detector(
        "github",
        re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})"),
    ),
    Detector("aws", re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])")),
    Detector("slack", re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9\-]{10,}")),
    Detector(
        "stripe",
        re.compile(r"(?<![A-Za-z0-9_])(?:sk_live|rk_live|sk_test)_[A-Za-z0-9]{16,}"),
    ),
    Detector("google", re.compile(rf"AIza{_WORD}{{35}}")),
    Detector("agentops", re.compile(r"aok_[a-z0-9]{8}_[0-9a-f]{64}")),
    Detector("bearer", re.compile(r"(?i)\bbearer\s+(?P<v>[A-Za-z0-9._~+/\-]{16,}=*)"), _group_v),
    Detector("iban", re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}[0-9]{2}[A-Z0-9 ]{11,38}"), _iban),
    Detector(
        "card",
        # The server uses possessive quantifiers (3.11+); every prefix of a run is a valid match
        # here, so the greedy form never backtracks and finds the same runs on 3.10.
        re.compile(r"(?<![0-9])(?<![0-9]{3}[ \-])[0-9]{3,}(?:[ \-][0-9]{3,})*"),
        _cards,
    ),
    Detector("high_entropy", re.compile(r"(?<![A-Za-z0-9+/_])[A-Za-z0-9+/_]{20,}={0,2}"), _entropy),
)


def _apply(text: str, det: Detector) -> str:
    out: list[str] = []
    last = pos = 0
    while (m := det.pattern.search(text, pos)) is not None:
        spans = det.confirm(text, m) if det.confirm else [m.span()]
        if not spans:
            pos = m.start() + 1
            continue
        for start, end in spans:
            out += (text[last:start], tag(det.cls))
            last = pos = end
    out.append(text[last:])
    return "".join(out)


def _split_at_bytes(text: str, limit: int) -> tuple[str, bool]:
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= limit:
        return text, False
    cut = limit
    while cut > 0 and raw[cut] & 0xC0 == 0x80:
        cut -= 1
    return raw[:cut].decode("utf-8", "surrogatepass"), True


def _may_match(text: str) -> bool:
    return (
        any(h in text for h in _HINTS)
        or "bearer" in text.lower()
        or any(p.search(text) for p in _HINT_PATTERNS)
    )


def redact_text(text: str) -> str:
    """Redact a plain string such as an exception message or a stack trace."""
    if len(text) < _MIN_MATCH:
        return text
    head, cut = _split_at_bytes(text, MAX_STRING_SCAN_BYTES)
    if cut:
        # shortcut: a token longer than 64 chars keeps its first part, which is then scanned alone.
        tail = _CUT_TOKEN.search(head, max(0, len(head) - _CUT_TOKEN_CHARS))
        head = head[: tail.start()] if tail else head
    if _may_match(head):
        for det in DETECTORS:
            head = _apply(head, det)
    return head + tag("unscanned") if cut else head


# JSON walk (engine.py).


def _string(s: str, depth: int) -> str:
    if s.lstrip().startswith(("{", "[")):
        try:
            parsed: object = json.loads(s)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return json.dumps(redact(parsed, depth), ensure_ascii=False)
    return redact_text(s)


def _plain_key(key: str, taken: dict[object, object]) -> str:
    """SDK only: the server refuses a secret in a key, so the key itself is redacted."""
    base = candidate = redact_text(key)
    n = 2
    while candidate in taken:
        candidate, n = f"{base} #{n}", n + 1
    return candidate


def redact(value: object, depth: int = 0) -> object:
    """Return a redacted copy of a JSON like value; the input is never mutated."""
    if depth > MAX_DEPTH:
        return tag("depth")
    if isinstance(value, dict):
        out: dict[object, object] = {}
        for k, v in value.items():
            cls = classify(str(k))
            out[_plain_key(str(k), out)] = tag(cls) if cls else redact(v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        items = [redact(v, depth + 1) for v in value]
        return items if isinstance(value, list) else tuple(items)
    if isinstance(value, str):
        return _string(value, depth)
    if value is None or isinstance(value, (int, float)):
        return value
    return redact_text(repr(value))
