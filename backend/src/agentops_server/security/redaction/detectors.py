"""Value detectors that replace credential and personal data spans inside strings.

Every pattern is free of ambiguous nested quantifiers, and every unbounded pattern starts with
a lookbehind so a rejected candidate cannot be retried from inside the same run.
"""

import base64
import json
import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from itertools import accumulate

Span = tuple[int, int]
Confirm = Callable[[str, re.Match[str]], list[Span]]

_CONTEXT_WORDS = ("password", "secret", "token", "key", "credential")
_CONTEXT_CHARS = 30
_MIN_ENTROPY = 4.0
_DOUBLE_SEPARATOR = re.compile(r"[ .\-]{2}")
_CARD_SEPARATOR = re.compile(r"[ \-]")
_NO_CARD_SEPARATOR = str.maketrans("", "", " -")
_LUHN_DOUBLED = str.maketrans("0123456789", "0246813579")
# A secret cut by the scan limit is too short to match, so its visible prefix is dropped too.
_CUT_TOKEN = re.compile(r"[A-Za-z0-9+/=_.\- ]{1,64}\Z")
_CUT_TOKEN_CHARS = 64


@dataclass(frozen=True, slots=True)
class Detector:
    cls: str
    pattern: re.Pattern[str]
    confirm: Confirm | None = None


def tag(cls: str, counts: dict[str, int]) -> str:
    counts[cls] = counts.get(cls, 0) + 1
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
    """Longest compact or 4-grouped IBAN prefix that passes the ISO 13616 mod 97 check."""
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
    """Every Luhn valid window of whole groups in one run, leftmost start and longest end first.

    Prefix sums give each window's Luhn total in O(1), so a run costs O(groups) in all.
    """
    run = m.group()
    lens = [len(g) for g in _CARD_SEPARATOR.split(run)]
    digits = run.translate(_NO_CARD_SEPARATOR)
    plain = list(map(int, digits))
    doubled = list(map(int, digits.translate(_LUHN_DOUBLED)))
    even, odd = plain[:], plain[:]
    even[0::2] = doubled[0::2]
    odd[1::2] = doubled[1::2]
    # Window [s, e) doubles the digits whose index has the parity of e.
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
                # Each separator before a group adds one char to the digit offset.
                spans.append((m.start() + s + i - 1, m.start() + e + k))
                i = k + 1
                break
    return spans


def _phone(_text: str, m: re.Match[str]) -> list[Span]:
    """Longest prefix ending on a whole digit group with 9 to 15 digits and no double separator."""
    cand = m.group()
    double = _DOUBLE_SEPARATOR.search(cand)
    part = cand[: double.start()] if double else cand
    best, count = 0, 0
    for i, c in enumerate(part):
        if c.isdigit():
            count += 1
            if (i + 1 == len(part) or not part[i + 1].isdigit()) and 9 <= count <= 15:
                best = i + 1
    return [(m.start(), m.start() + best)] if best else []


def _entropy(text: str, m: re.Match[str]) -> list[Span]:
    context = text[max(0, m.start() - _CONTEXT_CHARS) : m.start()].lower()
    if not any(w in context for w in _CONTEXT_WORDS):
        return []
    s = m.group()
    bits = -sum(n / len(s) * math.log2(n / len(s)) for n in Counter(s).values())
    return [m.span()] if bits >= _MIN_ENTROPY else []


_WORD = r"[A-Za-z0-9_\-]"

ALWAYS: tuple[Detector, ...] = (
    Detector(
        "private_key",
        re.compile(
            r"(?s)-{5}BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-{5}"
            r".*?(?:-{5}END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-{5}|\Z)"
        ),
    ),
    Detector(
        "jwt",
        # "{" encodes to "ey" or "ew" whatever follows it, and _jwt checks the header itself.
        re.compile(rf"(?<!{_WORD})e[wy]{_WORD}+\.{_WORD}+\.{_WORD}*"),
        _jwt,
    ),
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
    Detector(
        "bearer",
        re.compile(r"(?i)\bbearer\s+(?P<v>[A-Za-z0-9._~+/\-]{16,}=*)"),
        _group_v,
    ),
    Detector("iban", re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}[0-9]{2}[A-Z0-9 ]{11,38}"), _iban),
    Detector(
        "card",
        # Real card layouts only use groups of 3 or more digits, so a run is a stretch of those.
        re.compile(r"(?<![0-9])(?<![0-9]{3}[ \-])[0-9]{3,}+(?:[ \-][0-9]{3,}+)*+"),
        _cards,
    ),
)

EMAIL = Detector(
    "email",
    re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
)

PHONE = Detector(
    "phone",
    re.compile(r"(?<![A-Za-z0-9+(])[+(]?[0-9][0-9 ().\-]{7,24}[0-9](?![0-9])"),
    _phone,
)

# Last, so known formats keep their own class before the generic fallback.
ENTROPY = Detector(
    "high_entropy",
    # "=" only as trailing padding, so "credential=value" starts the run at the value.
    re.compile(r"(?<![A-Za-z0-9+/_])[A-Za-z0-9+/_]{20,}={0,2}"),
    _entropy,
)


def active(emails: bool, phones: bool) -> tuple[Detector, ...]:
    optional = (EMAIL,) * emails + (PHONE,) * phones
    return (*ALWAYS, *optional, ENTROPY)


def _apply(text: str, det: Detector, counts: dict[str, int]) -> str:
    out: list[str] = []
    last = pos = 0
    while (m := det.pattern.search(text, pos)) is not None:
        spans = det.confirm(text, m) if det.confirm else [m.span()]
        if not spans:
            pos = m.start() + 1
            continue
        for start, end in spans:
            out += (text[last:start], tag(det.cls, counts))
            last = pos = end
    out.append(text[last:])
    return "".join(out)


def _split_at_bytes(text: str, limit: int) -> tuple[str, bool]:
    """Cut text to at most limit utf-8 bytes on a character boundary."""
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= limit:
        return text, False
    cut = limit
    while cut > 0 and raw[cut] & 0xC0 == 0x80:
        cut -= 1
    return raw[:cut].decode("utf-8", "surrogatepass"), True


def scan(text: str, detectors: tuple[Detector, ...], limit: int, counts: dict[str, int]) -> str:
    head, cut = _split_at_bytes(text, limit)
    if cut:
        # shortcut: a token longer than 64 chars keeps its first part, which is then scanned alone.
        tail = _CUT_TOKEN.search(head, max(0, len(head) - _CUT_TOKEN_CHARS))
        head = head[: tail.start()] if tail else head
    for det in detectors:
        head = _apply(head, det, counts)
    return head + tag("unscanned", counts) if cut else head
