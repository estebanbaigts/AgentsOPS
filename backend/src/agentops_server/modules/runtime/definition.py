"""The v1 workflow definition: a step list checked once at creation, then stored immutable.

Every reference is resolved here, so a stored definition never names a missing input or a
step that has not run yet, and forward only branches let every run terminate.
"""

import json
import math
import re
from collections.abc import Iterator
from string import Template
from typing import Annotated, Any, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    StringConstraints,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)

from agentops_server.core.errors import ValidationFailedError
from agentops_server.core.text import MULTILINE_PRINTABLE, PRINTABLE

MAX_DEFINITION_BYTES: Final = 65536
MAX_INPUT_STRING: Final = 16384
RESERVED_NAMES: Final = frozenset({"input", "steps"})
TOOL_ARGS: Final = {"mock_search": frozenset({"query"}), "template": frozenset({"text"})}
ARG_NAMES: Final = frozenset().union(*TOOL_ARGS.values())
IDENTIFIER: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
type ErrorKind = Literal["rate_limited", "timeout", "provider_error"]
RETRYABLE: Final[tuple[ErrorKind, ...]] = ("rate_limited", "timeout", "provider_error")

Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
ProviderName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
ModelName = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=PRINTABLE)]
Prompt = Annotated[
    str, StringConstraints(min_length=1, max_length=16384, pattern=MULTILINE_PRINTABLE)
]
SystemPrompt = Annotated[str, StringConstraints(max_length=16384, pattern=MULTILINE_PRINTABLE)]
ArgText = Annotated[str, StringConstraints(max_length=4096, pattern=MULTILINE_PRINTABLE)]
Path = Annotated[
    str, StringConstraints(max_length=256, pattern=r"^[a-z][a-z0-9_]*(\.[a-z0-9][a-z0-9_]*)*$")
]
EqualsText = Annotated[str, StringConstraints(max_length=4096, pattern=MULTILINE_PRINTABLE)]


class PathTemplate(Template):
    """$name or ${steps.id.field}: dotted identifiers, still no expressions."""

    # No segment starts with _, so no path can name a dunder; (?a) keeps it ASCII under IGNORECASE.
    idpattern = r"(?a:[a-z][a-z0-9_]*(?:\.[a-z0-9][a-z0-9_]*)*)"


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class InputProperty(_Frozen):
    type: Literal["string", "integer", "number", "boolean"]


class InputSchema(_Frozen):
    # shortcut: a flat subset of JSON Schema, upgrade if users need nested input.
    type: Literal["object"] = "object"
    properties: dict[Identifier, InputProperty] = Field(default_factory=dict, max_length=32)
    required: list[Identifier] = Field(default_factory=list, max_length=32)

    @field_validator("properties", mode="before")
    @classmethod
    def _entries(cls, value: Any) -> Any:
        # One fixed error for the whole map: pydantic would put each client chosen key in loc.
        try:
            ok = (
                isinstance(value, dict)
                and len(value) <= 32
                and all(isinstance(k, str) and IDENTIFIER.fullmatch(k) for k in value)
                and all(InputProperty.model_validate(v) for v in value.values())
            )
        except ValidationError:
            ok = False
        if not ok:
            raise ValueError(
                "properties must map at most 32 names matching ^[a-z][a-z0-9_]{0,31}$"
                " to {type: string, integer, number or boolean}"
            )
        return value

    @model_validator(mode="after")
    def _check(self) -> Self:
        if RESERVED_NAMES & self.properties.keys():
            raise ValueError("input properties must not be named input or steps")
        if len(set(self.required)) != len(self.required):
            raise ValueError("required must not repeat a name")
        if not set(self.required) <= self.properties.keys():
            raise ValueError("required must name declared properties")
        return self


class Retry(_Frozen):
    max_attempts: int = Field(default=1, ge=1, le=5)
    backoff_s: float = Field(default=1.0, ge=0, le=30)
    on: list[ErrorKind] = Field(default_factory=lambda: list(RETRYABLE), max_length=len(RETRYABLE))

    @model_validator(mode="after")
    def _unique(self) -> Self:
        if len(set(self.on)) != len(self.on):
            raise ValueError("retry.on must not repeat an error kind")
        return self


class LLMStep(_Frozen):
    id: Identifier
    type: Literal["llm"]
    provider: ProviderName
    model: ModelName
    prompt_template: Prompt
    system_template: SystemPrompt | None = None
    max_tokens: int = Field(default=1024, ge=1, le=32768)
    temperature: float | None = Field(default=None, ge=0, le=2)
    timeout_s: int = Field(default=30, ge=1, le=300)
    retry: Retry = Field(default_factory=Retry)


class ToolStep(_Frozen):
    id: Identifier
    type: Literal["tool"]
    tool: Literal["mock_search", "template"]
    args: dict[str, ArgText]
    timeout_s: int = Field(default=10, ge=1, le=60)
    retry: Retry = Field(default_factory=Retry)

    @field_validator("args", mode="before")
    @classmethod
    def _known_names(cls, value: Any) -> Any:
        # An unknown key would be echoed in loc, once per entry.
        if isinstance(value, dict) and not value.keys() <= ARG_NAMES:
            raise ValueError(f"args takes only the names {sorted(ARG_NAMES)}")
        return value

    @model_validator(mode="after")
    def _allowed_args(self) -> Self:
        expected = TOOL_ARGS[self.tool]
        if self.args.keys() != expected:
            raise ValueError(f"{self.tool} takes exactly the args {sorted(expected)}")
        return self


class Condition(_Frozen):
    path: Path
    equals: EqualsText | int | bool | None


class BranchStep(_Frozen):
    id: Identifier
    type: Literal["branch"]
    if_: Condition = Field(alias="if")
    then: Identifier
    else_: Identifier = Field(alias="else")


def _step_type(value: Any) -> str | None:
    tag = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
    return tag if isinstance(tag, str) else None


Step = Annotated[
    Annotated[LLMStep, Tag("llm")]
    | Annotated[ToolStep, Tag("tool")]
    | Annotated[BranchStep, Tag("branch")],
    # A callable discriminator, since only it takes a custom error: the default quotes the value.
    Discriminator(
        _step_type,
        custom_error_type="step_type",
        custom_error_message="type must be llm, tool or branch",
    ),
]


def _templates(step: LLMStep | ToolStep | BranchStep) -> Iterator[tuple[str, str]]:
    """(field path inside the step, template text) of every template the step holds."""
    if isinstance(step, LLMStep):
        yield "prompt_template", step.prompt_template
        if step.system_template is not None:
            yield "system_template", step.system_template
    elif isinstance(step, ToolStep):
        for key, value in sorted(step.args.items()):
            yield f"args.{key}", value


def _resolves(path: str, properties: frozenset[str], earlier: frozenset[str]) -> bool:
    """An input property ($query or input.query) or an earlier step (steps.<id>.output...)."""
    head, *rest = path.split(".")
    if head == "steps":
        return len(rest) >= 2 and rest[0] in earlier and rest[1] == "output"
    if head == "input":
        return len(rest) == 1 and rest[0] in properties
    # Inputs are scalars, so a dotted path under one can never resolve.
    return not rest and head in properties


class WorkflowDefinition(_Frozen):
    deadline_s: int = Field(default=120, ge=1, le=600)
    input_schema: InputSchema = Field(default_factory=InputSchema)
    steps: list[Step] = Field(min_length=1, max_length=50)

    @model_validator(mode="before")
    @classmethod
    def _bounded(cls, data: Any) -> Any:
        # Runs before any field is parsed; default separators match the jsonb text form.
        if not isinstance(data, dict):
            return data
        try:
            size = len(json.dumps(data, ensure_ascii=False).encode())
        except (TypeError, ValueError):
            raise ValueError("definition must be JSON encodable as UTF-8") from None
        if size > MAX_DEFINITION_BYTES:
            raise ValueError(f"definition must be at most {MAX_DEFINITION_BYTES} bytes")
        return data

    @model_validator(mode="after")
    def _references(self) -> Self:
        properties = frozenset(self.input_schema.properties)
        positions: dict[str, int] = {}
        for index, step in enumerate(self.steps):
            if step.id in RESERVED_NAMES:
                raise ValueError(f"steps[{index}].id: input and steps are reserved")
            if step.id in positions:
                raise ValueError(f"steps[{index}].id: step ids must be unique")
            positions[step.id] = index
        for index, step in enumerate(self.steps):
            earlier = frozenset(s.id for s in self.steps[:index])
            for field, text in _templates(step):
                where = f"steps[{index}].{field}"
                template = PathTemplate(text)
                if not template.is_valid():
                    raise ValueError(f"{where}: invalid placeholder, write $$ for a literal $")
                if not all(_resolves(i, properties, earlier) for i in template.get_identifiers()):
                    raise ValueError(f"{where}: references an unknown input or a later step")
            if isinstance(step, BranchStep):
                if not _resolves(step.if_.path, properties, earlier):
                    raise ValueError(
                        f"steps[{index}].if.path: references an unknown input or a later step"
                    )
                for field, target in (("then", step.then), ("else", step.else_)):
                    if positions.get(target, -1) <= index:
                        raise ValueError(
                            f"steps[{index}].{field}: must name a step after the branch"
                        )
        return self


def stored(definition: WorkflowDefinition) -> dict[str, Any]:
    """The normalised form kept in workflows.definition, defaults included."""
    return definition.model_dump(mode="json", by_alias=True)


_EXPECTED: Final = {
    "string": f"a string of at most {MAX_INPUT_STRING} characters",
    "integer": "an integer",
    "number": "a finite number",
    "boolean": "a boolean",
}


def _type_ok(kind: str, value: object) -> bool:
    # bool is an int subclass, so it is refused first for the numeric types.
    if kind == "boolean":
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if kind == "integer":
        return isinstance(value, int)
    if kind == "number":
        return isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))
    return isinstance(value, str) and len(value) <= MAX_INPUT_STRING


def check_input(schema: InputSchema, value: dict[str, Any]) -> None:
    """Strict types, every required name, no unknown name; errors name the path, never the value."""
    if not value.keys() <= schema.properties.keys():
        # The unknown name is client text, so it stays out of the message.
        raise ValidationFailedError("input: unknown property")
    for name in schema.required:
        if name not in value:
            raise ValidationFailedError(f"input.{name}: required")
    for name, item in value.items():
        kind = schema.properties[name].type
        if not _type_ok(kind, item):
            raise ValidationFailedError(f"input.{name}: must be {_EXPECTED[kind]}")
