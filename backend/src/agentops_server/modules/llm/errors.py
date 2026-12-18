"""Typed provider errors: kind drives the runtime retry policy, messages stay generic."""

import re
from typing import ClassVar, Final

from agentops_server.core.errors import ValidationFailedError

# Letters and underscores only, so no key or URL fits in a kept provider code.
_CODE: Final = re.compile(r"[a-z_]{1,64}")
# The names below are the contract the runtime and the docs use, hence the N818 waivers.


class LLMError(Exception):
    kind: ClassVar[str] = "provider_error"
    message: ClassVar[str] = "LLM provider error"

    def __init__(self, *, code: str | None = None) -> None:
        super().__init__(self.message)
        self.code = code if isinstance(code, str) and _CODE.fullmatch(code) else None


class RateLimited(LLMError):  # noqa: N818
    kind, message = "rate_limited", "LLM provider rate limit reached"

    def __init__(self, *, retry_after_s: float | None = None, code: str | None = None) -> None:
        super().__init__(code=code)
        self.retry_after_s = retry_after_s


class Timeout(LLMError):  # noqa: N818
    kind, message = "timeout", "LLM provider timed out"


class ProviderError(LLMError):
    kind, message = "provider_error", "LLM provider error"


class InvalidRequest(LLMError):  # noqa: N818
    kind, message = "invalid_request", "LLM provider rejected the request"


class ProviderNotAllowed(ValidationFailedError):  # noqa: N818
    code, title = "provider_not_allowed", "The tenant does not allow this provider"


class ProviderNotConfigured(ValidationFailedError):  # noqa: N818
    code, title = "provider_not_configured", "This provider is not configured on the server"
