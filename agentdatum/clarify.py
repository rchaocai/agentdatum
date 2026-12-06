"""Clarification as a mechanism, not a piece of advice.

Two reference implementations put the decision to ask in the model's
hands: claude-code ships an option-dialogue tool whose *use* is decided
by the model, and WrenAI's architecture delegates ambiguity detection to
agent skill orchestration. This chapter takes the opposite position for
a data question. A caliber that was never fixed is not a wording problem:
it decides which column the statement aggregates, and a wrong guess is
indistinguishable from a correct answer until somebody checks the result.
Whether to ask is therefore decided by code, from the manifest, the
memory store and the compiler's refusal — never by a prompt that asks
the model to please check whether it is unsure.

Three shapes can require a question. A business term outside the metric
contract with no confirmed reading (`undefined_term`); a time or grain
phrase with no bound window (`missing_caliber`); and two equally short
join paths surfaced by the ch18 compiler (`ambiguous_path`). The first
two are detected before the first model turn; the third arrives as a
structured CompileError from a tool call and is turned into the same
option-shaped request.

Restraint is part of the mechanism. A term with one declared metric, a
term the user already confirmed in memory, and a caliber with a declared
default are all answered without a question. The default path is not
silent: it contributes an assumption note that travels into the answer
and into the grounding check's allowlist.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from agentdatum.memory import MemoryStore, ingest_session
from agentdatum.semantic.compile import CompileError
from agentdatum.semantic.model import Caliber, Manifest
from agentdatum.session import Event, Session

AmbiguityKind = Literal["undefined_term", "missing_caliber", "ambiguous_path"]
ResolutionSource = Literal["selected", "free_text", "default"]

HEADER_MAX = 12
MIN_OPTIONS = 2
MAX_OPTIONS = 4

# A free-text "Other" answer can still be definite. These are the shapes
# that say the user declined to choose; answering with one of them is not
# a caliber decision and must not be written into memory as one.
NON_ANSWERS = frozenset(
    {
        "",
        "随便",
        "都行",
        "无所谓",
        "你定",
        "你决定",
        "不知道",
        "不清楚",
        "默认",
        "按默认",
        "跳过",
        "skip",
        "other",
        "any",
    }
)

# Time phrases outside the declared calibers still count as ambiguity.
# The detector offers the same two windows rather than inventing a third
# reading of a phrase the contract never reviewed.
UNDECLARED_TIME_WORDS = ("近两周", "两周内", "近几周", "这阵子", "前阵子")
DEFAULT_TIME_OPTIONS: tuple[tuple[str, str, str], ...] = (
    ("近 7 天", "7", "统计窗口为最近 7 天"),
    ("近 30 天", "30", "统计窗口为最近 30 天"),
)

_CHAIN = re.compile(r"^\s*(\d+)\.\s*(\S.*)$")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


class ClarificationError(ValueError):
    """A clarification that cannot be resolved honestly. It is raised
    rather than collapsed into the first option, which would turn an
    unanswered question into an undocumented guess."""


@dataclass(frozen=True)
class Option:
    """One selectable reading. `label` is shown to the user, `value` is
    the fact the rest of the pipeline consumes; keeping them separate is
    what makes a pick deterministic instead of a string match on prose."""

    label: str
    value: str
    description: str = ""

    def __post_init__(self) -> None:
        if not self.label.strip() or not self.value.strip():
            raise ClarificationError("an option needs both a label and a value")

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "value": self.value,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, record: Mapping[str, object]) -> Option:
        return cls(
            str(record["label"]),
            str(record["value"]),
            str(record.get("description", "")),
        )


@dataclass(frozen=True)
class ClarificationRequest:
    """The question, as data. Every field has a consumer: `header` is the
    short chip a UI would render, `options` are the only legal answers,
    `default` is the fallback path, and `reason`/`hint` are what an auditor
    reads in the event log. `candidates` carries the join chains for a
    compiler-raised ambiguity, which no manifest caliber can describe."""

    kind: AmbiguityKind
    term: str
    question: str
    header: str
    options: tuple[Option, ...]
    default: str | None = None
    reason: str = ""
    hint: str = ""
    candidates: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # The bound is not cosmetic. One option is not a choice, and more
        # than four turns a caliber question into a questionnaire; both
        # would push the decision back onto the user in a worse form.
        if not MIN_OPTIONS <= len(self.options) <= MAX_OPTIONS:
            raise ClarificationError(
                f"a clarification needs {MIN_OPTIONS}-{MAX_OPTIONS} options, "
                f"got {len(self.options)}"
            )
        labels = [option.label for option in self.options]
        values = [option.value for option in self.options]
        if len(set(labels)) != len(labels) or len(set(values)) != len(values):
            raise ClarificationError("option labels and values must be unique")
        if not self.question.strip() or not self.header.strip():
            raise ClarificationError("question and header must not be empty")
        if len(self.header) > HEADER_MAX:
            raise ClarificationError(
                f"header exceeds {HEADER_MAX} characters: {self.header!r}"
            )
        if self.default is not None and self.default not in values:
            raise ClarificationError(
                f"default {self.default!r} is not one of the option values"
            )

    def render(self) -> str:
        lines = [f"请确认「{self.term}」的口径：{self.question}"]
        for i, option in enumerate(self.options, start=1):
            suffix = f" — {option.description}" if option.description else ""
            lines.append(f"  {i}. {option.label}{suffix}")
        if self.default is None:
            lines.append("  未设置默认口径；不回答时不会自动猜测。")
        else:
            label = next(o.label for o in self.options if o.value == self.default)
            lines.append(f"  未回答时按默认口径「{label}」处理，并在答案中标注假设。")
        if self.hint:
            lines.append(f"  {self.hint}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "term": self.term,
            "question": self.question,
            "header": self.header,
            "options": [option.to_dict() for option in self.options],
            "default": self.default,
            "reason": self.reason,
            "hint": self.hint,
            "candidates": list(self.candidates),
        }

    def event_payload(self) -> dict[str, object]:
        return self.to_dict()

    @classmethod
    def from_dict(cls, record: Mapping[str, object]) -> ClarificationRequest:
        options = tuple(
            Option.from_dict(dict(option))
            for option in (record.get("options") or [])  # type: ignore[union-attr]
        )
        default = record.get("default")
        return cls(
            kind=record["kind"],  # type: ignore[arg-type]
            term=str(record["term"]),
            question=str(record["question"]),
            header=str(record["header"]),
            options=options,
            default=str(default) if default is not None else None,
            reason=str(record.get("reason", "")),
            hint=str(record.get("hint", "")),
            candidates=tuple(str(c) for c in (record.get("candidates") or [])),
        )


@dataclass(frozen=True)
class Detection:
    """What the entrance gate decided. `request` is None when the
    question can proceed; `skipped` records why no question was asked,
    `assumptions` carries the notes an answer must display, and
    `resolved` carries calibers already confirmed in memory."""

    request: ClarificationRequest | None
    skipped: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    resolved: tuple[tuple[str, str], ...] = ()

    @property
    def asked(self) -> bool:
        return self.request is not None

    def assumption_literals(self) -> tuple[str, ...]:
        """Numbers inside an assumption note are口径 facts, not result
        values. Grounding's allowlist needs them so a sentence such as
        "按近 30 天口径" is not mistaken for an unsourced number."""
        return tuple(
            token for note in self.assumptions for token in _NUMBER.findall(note)
        )


@dataclass(frozen=True)
class Resolution:
    """The outcome of a user turn. `assumed` distinguishes a confirmed
    caliber from one taken by default — the answer template uses it to
    decide whether an assumption note must be displayed."""

    term: str
    fact: str
    value: str
    selected: str | None
    assumed: bool
    source: ResolutionSource
    note: str

    def assumption_literals(self) -> tuple[str, ...]:
        return _NUMBER.findall(self.note) if self.assumed else ()

    def to_dict(self) -> dict[str, object]:
        return {
            "term": self.term,
            "fact": self.fact,
            "value": self.value,
            "selected": self.selected,
            "assumed": self.assumed,
            "source": self.source,
            "note": self.note,
        }

    def event_payload(self) -> dict[str, object]:
        return self.to_dict()


def options_from_caliber(caliber: Caliber) -> tuple[Option, ...]:
    return tuple(
        Option(option.label, option.value, option.description)
        for option in caliber.options
    )


def ask_options(
    question: str,
    options: Sequence[Option],
    *,
    kind: AmbiguityKind,
    term: str,
    header: str | None = None,
    default: str | None = None,
    reason: str = "",
    hint: str = "",
    candidates: Sequence[str] = (),
) -> ClarificationRequest:
    """Build the option-shaped question. Exposed as a function so a
    compiler refusal and a manifest caliber produce exactly one shape,
    including the same uniqueness and count checks."""
    return ClarificationRequest(
        kind=kind,
        term=term,
        question=question,
        header=header or term[:HEADER_MAX],
        options=tuple(options),
        default=default,
        reason=reason,
        hint=hint,
        candidates=tuple(candidates),
    )


class AmbiguityDetector:
    """Decide, from data, whether a question must be asked.

    `manifest.calibers` is the only source of candidate readings. The
    glossary is deliberately not consulted: ch17 established that prose
    definitions are advice, and treating one as a confirmed caliber
    would reintroduce the guess this chapter removes. Memory, by
    contrast, holds calibers the user actually confirmed.
    """

    def __init__(self, manifest: Manifest) -> None:
        self._manifest = manifest
        self._metrics = frozenset(metric.name for metric in manifest.metrics)
        self._calibers = manifest.calibers

    def _remembered(self, memory: MemoryStore | None, term: str) -> str | None:
        if memory is None:
            return None
        for entry in memory.valid_entries():
            if entry.term == term and entry.kind in ("term", "correction"):
                return entry.content
        return None

    def detect(
        self,
        question: str,
        intent: Mapping[str, object] | None = None,
        *,
        memory: MemoryStore | None = None,
    ) -> Detection:
        """One question at a time. The first ambiguity that has no
        settled reading becomes the request; everything else is recorded
        as a skip or an assumption so the restraint is auditable."""
        skipped: list[str] = []
        assumptions: list[str] = []
        resolved: list[tuple[str, str]] = []
        request: ClarificationRequest | None = None

        for caliber in self._calibers:
            if not any(phrase and phrase in question for phrase in caliber.phrases()):
                continue
            remembered = self._remembered(memory, caliber.term)
            if remembered is not None:
                skipped.append(f"{caliber.term}: remembered")
                resolved.append((caliber.term, remembered))
                continue
            if caliber.kind == "term" and caliber.term in self._metrics:
                skipped.append(f"{caliber.term}: known_metric")
                continue
            if caliber.kind == "time" and intent is not None and intent.get("filters"):
                skipped.append(f"{caliber.term}: intent_has_filter")
                continue
            if caliber.settled:
                label = next(
                    o.label for o in caliber.options if o.value == caliber.default
                )
                skipped.append(f"{caliber.term}: settled_caliber={caliber.default}")
                assumptions.append(f"按{label}口径")
                continue
            if request is None:
                request = ask_options(
                    "本题按哪个指标统计？"
                    if caliber.kind == "term"
                    else "本题使用哪个统计窗口？",
                    options_from_caliber(caliber),
                    kind="undefined_term"
                    if caliber.kind == "term"
                    else "missing_caliber",
                    term=caliber.term,
                    default=caliber.default,
                    reason=caliber.note or f"契约未固定 {caliber.term!r} 的唯一口径",
                    hint="回复选项编号、选项文字或口径值即可。",
                )
            else:
                skipped.append(f"{caliber.term}: deferred_to_pending_question")

        if request is None:
            for word in UNDECLARED_TIME_WORDS:
                if word in question:
                    request = ask_options(
                        "本题使用哪个统计窗口？",
                        tuple(Option(*parts) for parts in DEFAULT_TIME_OPTIONS),
                        kind="missing_caliber",
                        term=word,
                        # The phrase is not declared, so it is still
                        # asked about. The fallback only applies when the
                        # user declines to choose; guessing a window
                        # without asking is the failure being removed.
                        default="30",
                        reason=(
                            "该时间词不在 manifest 的 calibers 段里，"
                            "没有已评审的默认窗口"
                        ),
                        hint="回复选项编号或天数即可。",
                    )
                    break

        return Detection(request, tuple(skipped), tuple(assumptions), tuple(resolved))

    def from_compile_error(self, exc: CompileError) -> ClarificationRequest | None:
        """Turn the compiler's `ambiguous_path` refusal into options. The
        refusal already carries both chains as detail lines; using those
        lines keeps the question and the compiler's diagnosis in one
        fact rather than recomputing paths in the interaction layer."""
        if exc.kind != "ambiguous_path":
            return None
        chains = tuple(
            match.group(2).strip()
            for line in exc.details
            if (match := _CHAIN.match(line)) is not None
        )
        if not MIN_OPTIONS <= len(chains) <= MAX_OPTIONS:
            # More than four equally short paths is a modelling problem,
            # not an interaction problem: no option dialogue honestly
            # presents it, so the ordinary refusal stands.
            return None
        options = tuple(
            Option(f"路径 {i}", chain, "按这条连接路径生成逻辑计划")
            for i, chain in enumerate(chains, start=1)
        )
        return ask_options(
            "存在多条等长连接路径，本次按哪条路径关联？",
            options,
            kind="ambiguous_path",
            term="连接路径",
            header="连接路径",
            reason=exc.message,
            hint=exc.hint,
            candidates=chains,
        )


class Clarifier:
    """The session-facing object: detect, then resolve, then record.

    `record` performs the three writes the chapter promises. The
    `clarified_term` event is folded by replay into the compactor's
    pinned facts (ch10); the same event is ingested into the memory
    store by ch11's narrow gate, which is idempotent and supersedes an
    older reading of the same term; and `clarification_resolved` is the
    annotation event a trace folds into a guardrail point.
    """

    def __init__(
        self,
        manifest: Manifest,
        *,
        memory: MemoryStore | None = None,
    ) -> None:
        self._detector = AmbiguityDetector(manifest)
        self._memory = memory

    @property
    def memory(self) -> MemoryStore | None:
        return self._memory

    def detect(
        self,
        question: str,
        intent: Mapping[str, object] | None = None,
    ) -> Detection:
        return self._detector.detect(question, intent, memory=self._memory)

    def from_compile_error(self, exc: CompileError) -> ClarificationRequest | None:
        return self._detector.from_compile_error(exc)

    def pending(self, events: Iterable[Event]) -> ClarificationRequest | None:
        """Rebuild the unanswered request from the log, not from an
        in-memory field. A resumed or reloaded session therefore asks the
        same question it asked before the process went away."""
        request: ClarificationRequest | None = None
        for event in events:
            if event.kind == "clarification_requested":
                request = ClarificationRequest.from_dict(event.payload)
            elif event.kind == "clarification_resolved":
                request = None
        return request

    def resolve(
        self,
        request: ClarificationRequest,
        answer: str | None,
    ) -> Resolution:
        """Map a user turn to exactly one option, or to the declared
        default with an assumption note. A free-text "Other" answer is
        accepted only when it names a known option value or label;
        otherwise it is treated as a non-answer, not as a new caliber."""
        text = (answer or "").strip()
        lowered = text.casefold()
        selected: Option | None = None
        source: ResolutionSource = "selected"

        for i, option in enumerate(request.options, start=1):
            if text in (str(i), option.label, option.value):
                selected = option
                break
        if selected is None and lowered not in NON_ANSWERS:
            for option in request.options:
                if (
                    option.value in text
                    or option.label in text
                    or option.value.casefold() in lowered
                ):
                    selected = option
                    source = "free_text"
                    break

        if selected is None:
            if request.default is None:
                raise ClarificationError(
                    f"{request.term!r} 没有默认口径，且回答 {text!r} 未选中任何选项；"
                    "不能自动猜测"
                )
            selected = next(
                option for option in request.options if option.value == request.default
            )
            source = "default"
            assumed = True
        else:
            assumed = False

        note = (
            f"按默认口径（{selected.label}）"
            if assumed
            else f"按用户确认口径（{selected.label}）"
        )
        fact = f"{request.term}：{selected.label}（{selected.value}）"
        if assumed:
            fact += "；未获明确回答，按默认口径处理"
        return Resolution(
            request.term,
            fact,
            selected.value,
            selected.label,
            assumed,
            source,
            note,
        )

    def record(
        self,
        session: Session,
        resolution: Resolution,
        *,
        request: ClarificationRequest,
        session_id: str,
    ) -> None:
        """Three writes, one source of truth. The memory store is fed by
        ch11's `ingest_session`, so its idempotence, correction chain and
        invalidation rules apply unchanged to a caliber confirmed here."""
        session.append(
            "clarified_term", {"term": resolution.term, "fact": resolution.fact}
        )
        payload = resolution.event_payload()
        payload["request_kind"] = request.kind
        session.append("clarification_resolved", payload)
        if self._memory is not None:
            ingest_session(
                self._memory,
                session.events,
                session_id=session_id,
                now=self._memory.now(),
            )


__all__ = [
    "AmbiguityDetector",
    "AmbiguityKind",
    "ClarificationError",
    "ClarificationRequest",
    "Clarifier",
    "Detection",
    "NON_ANSWERS",
    "Option",
    "Resolution",
    "ask_options",
    "options_from_caliber",
]
