"""Redaction of JSON-like values: key classification, value detectors and limits."""

import json
from dataclasses import dataclass

from agentops_server.security.redaction import detectors as det
from agentops_server.security.redaction import keys

MIB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class RedactionConfig:
    extra_denied_keys: frozenset[str] = frozenset()
    allowed_keys: frozenset[str] = frozenset()
    redact_emails: bool = False
    redact_phones: bool = False
    max_depth: int = 32
    max_string_scan_bytes: int = MIB


DEFAULT = RedactionConfig()


@dataclass(frozen=True, slots=True)
class RedactionResult:
    value: object
    counts: dict[str, int]


@dataclass(frozen=True, slots=True)
class _Run:
    config: RedactionConfig
    denied: tuple[tuple[str, ...], ...]
    allowed: frozenset[str]
    detectors: tuple[det.Detector, ...]
    counts: dict[str, int]

    def text(self, s: str) -> str:
        return det.scan(s, self.detectors, self.config.max_string_scan_bytes, self.counts)

    def string(self, s: str, depth: int) -> str:
        # Parsing is linear and each leaf keeps its own scan limit, so size never skips this.
        if s.lstrip().startswith(("{", "[")):
            try:
                parsed: object = json.loads(s)
            except (ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, dict | list):
                return json.dumps(self.walk(parsed, depth), ensure_ascii=False)
        return self.text(s)

    def walk(self, value: object, depth: int) -> object:
        if depth > self.config.max_depth:
            return det.tag("depth", self.counts)
        if isinstance(value, dict):
            out: dict[object, object] = {}
            for k, v in value.items():
                cls = keys.classify(str(k), self.denied, self.allowed)
                out[k] = det.tag(cls, self.counts) if cls else self.walk(v, depth + 1)
            return out
        if isinstance(value, list | tuple):
            items = [self.walk(v, depth + 1) for v in value]
            return items if isinstance(value, list) else tuple(items)
        if isinstance(value, str):
            return self.string(value, depth)
        if value is None or isinstance(value, int | float):
            return value
        return self.text(repr(value))


def _run(config: RedactionConfig) -> _Run:
    return _Run(
        config=config,
        denied=keys.denylist(config.extra_denied_keys),
        allowed=frozenset(keys.normalise(k) for k in config.allowed_keys),
        detectors=det.active(config.redact_emails, config.redact_phones),
        counts={},
    )


def redact(value: object, config: RedactionConfig = DEFAULT) -> RedactionResult:
    """Return a redacted copy of a JSON-like value; the input is never mutated."""
    run = _run(config)
    return RedactionResult(run.walk(value, 0), run.counts)


def redact_text(text: str, config: RedactionConfig = DEFAULT) -> RedactionResult:
    """Redact a plain string such as a log line or an exception message."""
    run = _run(config)
    return RedactionResult(run.text(text), run.counts)
