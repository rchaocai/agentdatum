"""Wire-shaped message and tool types for the agent loop.

Field names follow the Anthropic Messages protocol (tool_use / tool_result
/ system) so a real endpoint can replace the scripted model with no code
changes elsewhere.

A ToolSpec is a contract with two halves. The model-facing half is
name / description / input_schema — exactly what goes on the wire. The
runtime half is timeout_s: a ceiling the registry enforces at home, never
sent to the model, which cannot be trusted to budget itself.

A ToolResult is an envelope. On success, output carries the text the
model reads. On failure, error carries the structured cause (kind,
message, retry_hint) and output carries its rendered form — the wire
speaks text, the log speaks structure, and both are filled at one place.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

# Tool-facing error kinds, one per pipeline stage that can reject: the
# lookup, the validator, the tool's own semantic refusal, the watchdog,
# and execution itself.
ErrorKind = Literal["unknown_tool", "invalid_args", "rejected", "timeout", "exec_error"]

DEFAULT_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class ToolSpec:
    """A tool as the model sees it, plus the ceiling the runtime holds.

    timeout_s never reaches the model: the wire gets name, description,
    and input_schema only (see model.tools_wire).
    """

    name: str
    description: str
    input_schema: dict
    timeout_s: float = DEFAULT_TIMEOUT_S
    # Short face for the system prompt. The wire keeps the FULL
    # description; repeating it in the prompt doubles capability wording
    # (WrenAI takes the first line for exactly this reason). Leaving this
    # empty falls back to the description's first line.
    prompt_summary: str = ""

    def summary(self) -> str:
        return (self.prompt_summary or self.description).strip().split("\n", 1)[0]


@dataclass(frozen=True)
class ToolCall:
    """The model asking to run a tool. id ties the result back to the call."""

    id: str
    name: str
    args: dict


@dataclass(frozen=True)
class ToolError:
    """A rejection the model can act on: what kind, what went wrong,
    and how to fix it. retry_hint is a protocol field, not a courtesy —
    "which parameter, what type instead" turns the next turn into a
    correction instead of a guess.

    `details` is log-only structured context: a dry-plan refusal carries
    its whole report here so the loop can write an attributable event
    without parsing the wire text. render_error never reads it."""

    kind: ErrorKind
    message: str
    retry_hint: str
    details: dict[str, Any] | None = None


class ToolRejected(Exception):
    """A tool's own semantic refusal, thrown from inside the tool body.

    The call parsed — args validated, the tool exists — but it names
    something the tool refuses to act on (a skill the library does not
    hold, a reference file the skill does not declare). The registry
    maps it to a failing result with kind "rejected": a miss the model
    can correct from, distinct from exec_error, which means the tool
    tried and the attempt itself failed."""

    def __init__(
        self, message: str, retry_hint: str, *, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.error = ToolError("rejected", message, retry_hint, details)


@dataclass(frozen=True)
class ToolResult:
    id: str
    ok: bool
    output: str  # model-facing text; on failure, the rendered error
    error: ToolError | None = None


def render_error(error: ToolError) -> str:
    """The wire form of an error: kind, cause, fix — three lines max."""
    return f"{error.kind}: {error.message}\nfix: {error.retry_hint}"


Kind = Literal["system", "user", "assistant", "tool_call", "tool_result"]


@dataclass(frozen=True)
class Message:
    """One entry in the conversation. The kind decides which field is set."""

    kind: Kind
    text: str | None = None  # system / user / assistant
    tool_call: ToolCall | None = None  # kind == "tool_call"
    tool_result: ToolResult | None = None  # kind == "tool_result"
