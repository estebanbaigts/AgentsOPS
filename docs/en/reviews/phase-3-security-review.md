# Phase 3: Security review

This document covers the security gates reached in Phase 3. Phase 3 reaches one gate, gate 5 (external LLM integrations). It is reviewed in parts, as the steps that bring LLM calls land: first the provider integrations, then the steps that call them.

## Gate 5, part 1: provider integrations

Date: 2026-12-18

### Scope

Phase 3 step 3: the `modules/llm` package (request and response types, errors, `MockProvider`, the OpenAI compatible and Anthropic providers, the registry and `resolve`), the six provider settings and their validators in `core/config.py`, the registry lifecycle in `main.py`, and httpx moving from the dev group to the runtime dependencies. Not committed yet.

Nothing calls the providers yet. The runtime, its quotas and the `llm_judge` evaluator will be reviewed in the next parts of gate 5.

### Method

Three reviewers worked with one lens each: secrets, protocol and lifecycle. They reported 11 findings, which come down to 8 distinct problems, since three were raised by two lenses. None is critical. The fixer reproduced all of them, wrote a failing test for each first (32 test cases failed on the old code), then fixed the root causes.

The final gate ran ruff, the ruff format check, strict mypy, the uv lockfile check and the full suite under coverage, then mutation testing on a scratch copy outside the repo. Each of the 15 mutations that undo a fix made a test fail, and so did the mutations of the core controls: keys in logs, kept exception context, the raw body in a message, `follow_redirects`, the status mapping, the deadline, the `Retry-After` caps, the base URL checks, the allowlist checks in `resolve` and the reserved names. Three mutations survived: removing the body cap, `trust_env=True` and `verify=False`. The gate also confirmed two regressions with executed probes and failed the step on one major test gap.

The gate fixes closed its 5 findings, each after a regression test failed on the old code (9 failed before the fixes). With both cap checks removed, the new cap tests fail, and the `trust_env` and `verify` mutations each fail the new client test. The full mutation script was not rerun.

### Findings

| Severity | Problem | Outcome |
| - | - | - |
| Major | A `Retry-After` date with a huge year or offset made `parsedate_to_datetime` raise `OverflowError`, which left `complete()` raw instead of `RateLimited`. | Fixed. The parser treats it as unreadable, so the 429 stays `RateLimited` with `retry_after_s` null. |
| Major | A deeply nested JSON error body, well under the cap, made `json.loads` raise `RecursionError`, which left `complete()` raw instead of `ProviderError`. Two lenses reported it. | Fixed. The error code reader treats it as no code, and the status maps as usual. |
| Major | A lone UTF-16 surrogate in a prompt, which tenant JSON can carry, raised a raw `UnicodeEncodeError` while httpx encoded the body. | Fixed. `Message.content` and `LLMRequest.system` must encode as UTF-8, so the request is refused before any provider runs, the mock included. |
| Major | The clients were built in `create_app` and closed for good at shutdown, so any call after a first lifespan raised a bare httpx `RuntimeError`. | Fixed. The lifespan builds the registry at startup and closes it at shutdown, and a call on a closed client raises `ProviderError`. |
| Minor | API keys were not validated. A trailing newline or a non ASCII character failed inside httpx while it built the headers, with the key on the error path. Two lenses reported it. | Fixed. Both key settings must be printable ASCII without whitespace, and startup fails with a message that names the field only. |
| Minor | The 4 MiB cap counted decompressed bytes after each network read, so a gzip bomb could expand in memory before the check. Two lenses reported it. | Fixed. Requests send `Accept-Encoding: identity`, and a compressed body is refused before it is read. |
| Minor | The base URL check parsed with `urlsplit`, and httpx parses differently, so a value such as `https://[v1.x]/` passed startup and then failed every call with a raw `httpx.InvalidURL`. | Fixed. The value is parsed with `httpx.URL` too, and both hosts must agree. |
| Minor | `LLMResponse` had no upper bound on token counts, latency or model, and the parsers accepted numbers sent as strings, so an endpoint could return `prompt_tokens` of 10^15 or a model name of 100k characters. | Fixed. Token counts reuse the strict `Tokens` type (0 to 100000000), latency stops at 2^31 - 1, `model` is 1 to 128 printable characters, and a violation becomes `ProviderError`. |
| Major (final gate) | No test checked the 4 MiB cap. The oversized bodies were only spaces, which fail JSON parsing anyway, so removing both cap checks kept the 217 tests of `tests/llm` green. | Fixed. The bodies start with valid JSON and are padded past the cap, one with `Content-Length` and one streamed without it. |
| Minor (final gate) | Nothing tested `trust_env=False` or `verify=True`, because httpx ignores both when a test passes its own transport. | Fixed. A test builds the default client with `HTTPS_PROXY` set and checks that no proxy is mounted and that TLS requires certificates. |
| Minor (final gate) | Regression of the base URL fix: httpx returns the IDNA decoded host, so every punycode host was refused. | Fixed. The comparison uses httpx's ASCII host, and a punycode URL is in the accepted test list. |
| Minor (final gate) | Regression of the gzip fix: a compressed error response became `ProviderError`, so a 429 lost `RateLimited` and its `retry_after_s`, and a 408 or 504 lost `Timeout`. An empty `Content-Encoding` header was refused as well. | Fixed. A compressed error status maps from its status without reading the body, a compressed success body is still refused, and an empty header counts as identity. |
| Minor (final gate) | `finish_reason` had no bound, so a provider could return several MB that the runtime would later store. | Fixed. It is at most 64 printable characters, else `ProviderError`. `provider` stays unbounded, because it is always the server's own provider name, never a value from the response. |

### Verdict

Gate 5, part 1 (provider integrations) passes: no critical finding, and no major finding is still open. Gate 5 as a whole stays open until the runtime and the judge are reviewed.

Tests at the end of the step: 1244 passing, 95% coverage (100% on `modules/llm` and `main.py`, 99% on `core/config.py`, whose one missed line is `get_settings()`), ruff, ruff format check and strict mypy clean.

### Residual risks

- Every provider test uses an httpx mock transport. The real OpenAI and Anthropic endpoints have not been called.
- The connection limits and the 5 s connect timeout have no test.
- The two cap checks cover each other: removing only one of them still passes, because the other one rejects the body.
- The client test reads private httpx attributes (`_mounts` and the pool's TLS context), so an httpx upgrade can break it.
- Frame locals and an httpx exception's context can still hold the request headers. An error handler that records them (a Sentry style "include locals" option) would expose the provider key. Nothing of the kind is configured.
- The OpenAI compatible provider sends `max_tokens`. Newer OpenAI models expect `max_completion_tokens`, which the runtime step must check.
- The `allowed_providers` vocabulary is still a code constant, so the server holds one OpenAI compatible endpoint at most.

The full list is in [security-model.md § Known limitations and residual risks](../security-model.md#known-limitations-and-residual-risks).
