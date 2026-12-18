"""Provider neutral request, response and protocol."""

from typing import Annotated, Final, Literal, Protocol

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from agentops_server.core.text import PRINTABLE
from agentops_server.modules.executions.schemas import Tokens

INT_MAX: Final = 2**31 - 1
ModelName = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=PRINTABLE)]


def _utf8(value: str) -> str:
    # A lone surrogate from tenant JSON would otherwise fail later, inside a provider call.
    try:
        value.encode()
    except UnicodeEncodeError:
        raise ValueError("must be valid UTF-8") from None
    return value


Prompt = Annotated[str, AfterValidator(_utf8)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Message(_Frozen):
    role: Literal["user", "assistant"]
    # Prompts stay out of reprs, so a logged request never carries them.
    content: Prompt = Field(repr=False)


class LLMRequest(_Frozen):
    model: ModelName
    system: Prompt | None = Field(default=None, repr=False)
    messages: tuple[Message, ...] = Field(min_length=1, max_length=100)
    max_tokens: int = Field(default=1024, ge=1, le=32768)
    temperature: float | None = Field(default=None, ge=0, le=2)
    timeout_s: float = Field(default=30, ge=1, le=300)


class LLMResponse(_Frozen):
    provider: str
    model: ModelName
    text: str = Field(repr=False)
    input_tokens: Tokens
    output_tokens: Tokens
    latency_ms: int = Field(ge=0, le=INT_MAX)
    finish_reason: Annotated[str, StringConstraints(max_length=64, pattern=PRINTABLE)] | None


class LLMProvider(Protocol):
    @property
    def name(self) -> str:
        """The canonical gen_ai.system value."""
        ...

    async def complete(self, request: LLMRequest) -> LLMResponse: ...
