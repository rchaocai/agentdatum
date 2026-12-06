"""Classified, bounded repair driven by external feedback.

A failed statement can be sent back to the model in two very different
ways. "Try again" spends a turn on the same guess; a classified refusal
spends it on a specific defect. This module implements the second shape,
with four constraints that the repair literature and the chapter's own
experiments both impose:

1. Feedback has a ladder. Self-review < a dry-plan diagnosis < an
   execution error < a truth comparison. A self-assessment never drives a
   repair and never counts as evidence that a repair worked.
2. Classification reads structured codes, not prose. Every failure
   carries an origin (which stage produced it) and a code (what that
   stage called it); the message is for the model, not for branching.
3. Actions come from a table keyed by error class, and every class has
   its own attempt ceiling. The global ceiling is bounded by ch08's tool
   budget, so a repair loop cannot outlive the run it belongs to.
4. Escalation is an exit, not an exception. When the budget or the
   class ceiling is spent, the loop produces a Handoff carrying the error
   history and the strategies already tried; a human starts from a
   diagnosis instead of from the beginning.

Lessons have two scopes. Within one session a recovered failure is
injected into the next turn directly. Across sessions a lesson may only
be recalled when it is verified by the judge or a human reviewer,
belongs to the same semantic domain and error class, and has not aged
out. An unverified or foreign lesson is not merely ranked lower — it is
not returned at all, because a stale correction is a wrong caliber with
a confident face.

Reference shapes: WrenAI's ErrorCode / ErrorPhase
(`core/wren/src/wren/model/error.py:9-46`) and the SDK's
`should_propagate` + per-phase ModelRetry (`sdk/wren-pydantic/.../
_errors.py:44-163`, `retries=2` in `_tools.py`); claude-code's bounded
API-layer retry (`src/services/api/withRetry.ts:52-55,696-787`). Neither
reference ships a class-to-action table or a runtime handoff — both are
designed here, and the difference is stated in the chapter's comparison
tables.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from agentdatum.budget import Budget
from agentdatum.messages import ToolResult

ErrorClass = Literal["syntax", "semantic", "timeout", "budget", "result_anomaly"]
FeedbackSource = Literal["self_check", "dry_plan", "execution", "truth"]
RepairAction = Literal[
    "transpile_retry",
    "recompile_with_hint",
    "replan",
    "narrow_scope",
    "escalate",
]
FailureOrigin = Literal[
    "tool_contract",
    "dry_plan",
    "engine",
    "judge",
    "result",
    "budget",
    "self_check",
]
# A str rather than the literal union: a lesson is loaded from a JSONL
# file that anyone can edit, so the verifier is checked on write and on
# recall instead of trusting the type annotation.
VERIFIED_SOURCES = frozenset({"execution_truth", "judge", "human_review"})

DEFAULT_MAX_AGE_DAYS = 30.0
EXTREME_FACTOR = 20.0
UNIT_RATIO_FLOOR = 100.0

# The ladder is ordinal, not a score. Nothing above rank 0 may be used
# as a completion verdict, and rank 0 may not drive a repair at all.
FEEDBACK_RANK: Mapping[FeedbackSource, int] = MappingProxyType(
    {"self_check": 0, "dry_plan": 1, "execution": 2, "truth": 3}
)

_ORIGIN_CLASS: Mapping[FailureOrigin, ErrorClass] = MappingProxyType(
    {
        "tool_contract": "syntax",
        "dry_plan": "semantic",
        "engine": "syntax",
        "judge": "result_anomaly",
        "result": "result_anomaly",
        "budget": "budget",
        "self_check": "semantic",
    }
)

_ORIGIN_SOURCE: Mapping[FailureOrigin, FeedbackSource] = MappingProxyType(
    {
        "self_check": "self_check",
        "dry_plan": "dry_plan",
        "tool_contract": "execution",
        "engine": "execution",
        "result": "execution",
        "budget": "execution",
        "judge": "truth",
    }
)

# Code-level overrides. A dry-plan refusal is semantic by default but
# its structural refusals are syntax-shaped; a timeout is a timeout from
# whichever stage reports it. No message substring is inspected here.
_CODE_CLASS: Mapping[str, ErrorClass] = MappingProxyType(
    {
        "unparseable": "syntax",
        "unknown_tool": "syntax",
        "invalid_args": "syntax",
        "unknown_table": "syntax",
        "unknown_column": "syntax",
        "unknown_reference": "syntax",
        "plan_sql_mismatch": "syntax",
        "parse_valid": "syntax",
        "refs_exist": "syntax",
        "plan_equivalent": "syntax",
        "timeout": "timeout",
        "engine_timeout": "timeout",
        "budget_exceeded": "budget",
        "row_cap": "budget",
        "cost_warning": "budget",
        "self_review": "semantic",
    }
)


def now_utc() -> datetime:
    return datetime.now(UTC)


def feedback_rank(source: FeedbackSource) -> int:
    return FEEDBACK_RANK[source]


def admissible(source: FeedbackSource, minimum: FeedbackSource) -> bool:
    """Self-review is a fact worth logging and nothing more. Requiring a
    minimum of dry-plan feedback is what keeps the ladder from collapsing
    into "the model said it fixed it"."""
    return feedback_rank(source) >= feedback_rank(minimum)


@dataclass(frozen=True)
class Failure:
    """One observed failure, as the stage that produced it named it.

    `origin` plays the role of an ErrorPhase and `code` of an ErrorCode.
    `rule` is the stable dry-plan rule identifier, when one exists — it
    is what a repair loop counts, not `message`."""

    origin: FailureOrigin
    code: str
    message: str
    hint: str = ""
    rule: str = ""
    qid: str = ""
    sql: str = ""

    def render(self) -> str:
        suffix = f" rule={self.rule}" if self.rule else ""
        return f"[{self.origin}] {self.code}{suffix}: {self.message}"

    def to_dict(self) -> dict[str, object]:
        return {
            "origin": self.origin,
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "rule": self.rule,
            "qid": self.qid,
        }

    @classmethod
    def from_result(
        cls, result: ToolResult, *, qid: str = "", sql: str = ""
    ) -> Failure | None:
        """Lift a wire result into a classified shape without reading the
        rendered text. A dry-plan refusal is recognised by its structured
        `details`, not by its wording; everything else falls back to the
        tool contract's ErrorKind. Results without an error (a call that
        was never dispatched) are not repairable facts."""
        if result.ok or result.error is None:
            return None
        error = result.error
        details = error.details or {}
        if details.get("event") == "dry_plan_failed":
            payload = details.get("payload")
            report = payload if isinstance(payload, dict) else {}
            return cls(
                "dry_plan",
                str(report.get("kind", "dry_plan_failed")),
                error.message,
                error.retry_hint,
                str(report.get("rule", "")),
                qid,
                sql,
            )
        return cls(
            "tool_contract" if error.kind != "exec_error" else "engine",
            "engine_error" if error.kind == "exec_error" else error.kind,
            error.message,
            error.retry_hint,
            "",
            qid,
            sql,
        )


@dataclass(frozen=True)
class ClassifiedError:
    error_class: ErrorClass
    source: FeedbackSource
    code: str
    rationale: str  # stable identifier: taxonomy/<origin>/<code>


@dataclass(frozen=True)
class ErrorTaxonomy:
    """Five classes, each with the feedback source that reported it.

    Tables are injected so a test can replace one mapping and prove that
    classification follows the table rather than a hard-coded branch.
    The engine origin is deliberately coarse: DuckDB's exception text is
    not a contract, so an engine refusal is reported as `engine_error`
    and classified as syntax-shaped. That heuristic is a known limit."""

    origin_class: Mapping[FailureOrigin, ErrorClass] = _ORIGIN_CLASS
    code_class: Mapping[str, ErrorClass] = _CODE_CLASS
    origin_source: Mapping[FailureOrigin, FeedbackSource] = _ORIGIN_SOURCE

    def classify(self, failure: Failure) -> ClassifiedError:
        error_class = self.code_class.get(
            failure.code, self.origin_class[failure.origin]
        )
        source = self.origin_source[failure.origin]
        return ClassifiedError(
            error_class,
            source,
            failure.code,
            f"taxonomy/{failure.origin}/{failure.code}",
        )


@dataclass(frozen=True)
class RepairRule:
    action: RepairAction
    max_attempts: int
    note: str


DEFAULT_RULES: Mapping[ErrorClass, RepairRule] = MappingProxyType(
    {
        "syntax": RepairRule(
            "transpile_retry",
            1,
            "让模型在文本层重试一次：重解析并重新转译，不重复同一条语句",
        ),
        "semantic": RepairRule(
            "recompile_with_hint",
            2,
            "让模型带 rule 与 hint 回编译层重新生成，口径由诊断指出",
        ),
        "timeout": RepairRule(
            "narrow_scope",
            1,
            "让模型收窄扫描范围并提示预算；这是缓解，不是对原因的修复",
        ),
        "budget": RepairRule(
            "escalate",
            0,
            "预算是运行预算的硬边界，一次也不重试，直接交人工",
        ),
        "result_anomaly": RepairRule(
            "replan",
            1,
            "让模型回计划层核对口径，由真值比对判定",
        ),
    }
)

SUGGESTIONS: Mapping[ErrorClass, str] = MappingProxyType(
    {
        "syntax": "检查方言出口与计划绑定地址，必要时补充契约内的引用",
        "semantic": "复核规则表命中的口径（枚举归一化、类型字面量、声明连接键）",
        "timeout": "把反复出现的超时归因到 metric 过滤条件，交由语义模型 CI 复核",
        "budget": "调高预算或拆分任务由人决定；不要在预算耗尽后继续重试",
        "result_anomaly": "用 golden 结果集核对口径，检查空集、极端值与单位换算",
    }
)


@dataclass(frozen=True)
class RepairPolicy:
    """One row per error class. `max_attempts` caps the whole loop; a
    per-class ceiling caps one defect no matter how much budget is left,
    so a loop cannot spend every turn on the same wrong join key."""

    rules: Mapping[ErrorClass, RepairRule] = DEFAULT_RULES
    max_attempts: int = 3
    min_feedback: FeedbackSource = "dry_plan"

    def __post_init__(self) -> None:
        if self.max_attempts < 0:
            raise ValueError("max_attempts must be non-negative")
        if set(self.rules) != set(DEFAULT_RULES):
            raise ValueError("the policy table must cover all five error classes")
        if not admissible(self.min_feedback, "dry_plan"):
            raise ValueError("self_check cannot be the minimum feedback source")

    def rule_for(self, error_class: ErrorClass) -> RepairRule:
        return self.rules[error_class]


@dataclass(frozen=True)
class Handoff:
    """The exit a human receives: what failed, in what order, what was
    tried, and where to look next. Nothing here is inferred from a model
    self-assessment."""

    reason: str
    domain: str
    qid: str
    failures: tuple[Failure, ...]
    tried: tuple[RepairAction, ...]
    suggestion: str

    def event_payload(self) -> dict[str, object]:
        return {
            "action": "escalate",
            "reason": self.reason,
            "domain": self.domain,
            "qid": self.qid,
            "failures": [failure.to_dict() for failure in self.failures],
            "tried": list(self.tried),
            "suggestion": self.suggestion,
        }

    def render(self) -> str:
        lines = [
            f"[handoff] reason={self.reason} domain={self.domain} qid={self.qid}",
            f"  error history ({len(self.failures)}):",
        ]
        for index, failure in enumerate(self.failures, start=1):
            lines.append(f"    {index}. {failure.render()}")
        lines.append(
            f"  tried strategies: {', '.join(self.tried) if self.tried else '(none)'}"
        )
        lines.append(f"  suggestion: {self.suggestion}")
        return "\n".join(lines)


def escalate(
    diagnosis: ClassifiedError,
    *,
    failures: tuple[Failure, ...] = (),
    tried: tuple[RepairAction, ...] = (),
    domain: str = "",
    qid: str = "",
    reason: str = "",
    suggestion: str = "",
) -> Handoff:
    """Build the handoff. The reason is supplied by the caller that knows
    which ceiling was spent; the suggestion comes from the class table,
    not from a model's guess about what to do next."""
    return Handoff(
        reason or f"{diagnosis.error_class} repair exhausted",
        domain,
        qid,
        failures,
        tried,
        suggestion or SUGGESTIONS[diagnosis.error_class],
    )


@dataclass(frozen=True)
class RepairDecision:
    action: RepairAction
    error_class: ErrorClass
    source: FeedbackSource
    attempt: int
    rationale: str
    rule: str
    hint: str
    accepted: bool
    reason: str
    lesson_count: int = 0
    handoff: Handoff | None = None

    def event_payload(self) -> dict[str, object]:
        return {
            "action": self.action,
            "error_class": self.error_class,
            "source": self.source,
            "attempt": self.attempt,
            "rationale": self.rationale,
            "rule": self.rule,
            "accepted": self.accepted,
            "reason": self.reason,
            "lesson_count": self.lesson_count,
            "hint": self.hint,
            "handoff": self.handoff.event_payload() if self.handoff else None,
        }

    def render(self) -> str:
        state = "accepted" if self.accepted else "not admitted"
        return (
            f"  attempt={self.attempt} class={self.error_class} "
            f"source={self.source} action={self.action} {state}\n"
            f"    rule={self.rule or '-'} reason={self.reason}"
        )


@dataclass(frozen=True)
class Lesson:
    """A verified correction. `error_class` and `domain` are the recall
    gate; `verified_by` records who is entitled to assert that the fix
    was correct. `created_at` is ISO-8601 UTC and drives expiry."""

    error_class: ErrorClass
    domain: str
    qid: str
    lesson: str
    verified_by: str
    created_at: str

    def render(self) -> str:
        return (
            f"[{self.error_class}/{self.domain}] {self.lesson} "
            f"(verified_by={self.verified_by}, qid={self.qid})"
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "error_class": self.error_class,
            "domain": self.domain,
            "qid": self.qid,
            "lesson": self.lesson,
            "verified_by": self.verified_by,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Lesson:
        return cls(
            str(data["error_class"]),  # type: ignore[arg-type]
            str(data["domain"]),
            str(data["qid"]),
            str(data["lesson"]),
            str(data["verified_by"]),
            str(data["created_at"]),
        )


class LessonStore:
    """Append-only JSONL of verified corrections.

    Recall is a gate, not a ranking: a different domain, a different
    error class, an unverified author, or an aged entry is excluded
    outright. Reading tolerates no unknown record shape — the file is a
    store of facts, and a fact it cannot fold fails loudly."""

    def __init__(
        self,
        path: Path,
        *,
        max_age_days: float = DEFAULT_MAX_AGE_DAYS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._max_age = timedelta(days=max_age_days)
        self._clock = clock or now_utc

    @property
    def path(self) -> Path:
        return self._path

    def now(self) -> datetime:
        """Injectable so a demo or test can fix the clock and reproduce
        exactly which lessons have aged out."""
        return self._clock()

    def record(self, lesson: Lesson) -> None:
        if lesson.verified_by not in VERIFIED_SOURCES:
            raise ValueError(
                f"lesson needs judge or human verification: {lesson.verified_by!r}"
            )
        # Rejecting an unparseable timestamp at write time keeps recall
        # from having to guess whether an old entry has expired.
        datetime.fromisoformat(lesson.created_at)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(lesson.to_dict(), ensure_ascii=False) + "\n")

    def entries(self) -> tuple[Lesson, ...]:
        if not self._path.exists():
            return ()
        lessons: list[Lesson] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if "error_class" not in record:
                raise ValueError(f"unknown lesson record: {record!r}")
            lessons.append(Lesson.from_dict(record))
        return tuple(lessons)

    def recall(
        self,
        error_class: ErrorClass,
        domain: str,
        *,
        now: datetime | None = None,
    ) -> tuple[Lesson, ...]:
        current = now or self._clock()
        return tuple(
            lesson
            for lesson in self._valid(current)
            if lesson.error_class == error_class and lesson.domain == domain
        )

    def recall_domain(
        self, domain: str, *, now: datetime | None = None
    ) -> tuple[Lesson, ...]:
        """Startup recall: the new session has no error class yet, so the
        gate can only be the domain, verification and age."""
        current = now or self._clock()
        return tuple(
            lesson for lesson in self._valid(current) if lesson.domain == domain
        )

    def _valid(self, current: datetime) -> tuple[Lesson, ...]:
        out: list[Lesson] = []
        for lesson in self.entries():
            if lesson.verified_by not in VERIFIED_SOURCES:
                continue
            created = datetime.fromisoformat(lesson.created_at)
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if current - created > self._max_age:
                continue
            out.append(lesson)
        return tuple(out)


def detect_result_anomalies(
    rows: Sequence[Sequence[object]],
    *,
    baseline_mean: float | None = None,
    unit_ratio: float | None = None,
) -> tuple[str, ...]:
    """Three explicit heuristics, and nothing more.

    An empty result, a first numeric column whose mean is more than
    EXTREME_FACTOR times a declared baseline, or an observed/declared
    unit ratio at least UNIT_RATIO_FLOOR. The rules are incomplete by
    design: they cannot recognise a plausible-looking wrong caliber, and
    the chapter says so instead of implying coverage."""
    found: list[str] = []
    if not rows:
        found.append("empty_result")
    if baseline_mean is not None and baseline_mean > 0 and rows:
        values = [
            value
            for row in rows
            for value in row[:1]
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        ]
        if values and sum(values) / len(values) > EXTREME_FACTOR * baseline_mean:
            found.append("extreme_value")
    if unit_ratio is not None and abs(unit_ratio) >= UNIT_RATIO_FLOOR:
        found.append("unit_mismatch")
    return tuple(found)


@dataclass
class RepairLoop:
    """One loop per session, with a project-level lesson store beside it.

    `max_attempts` is bounded by the ch08 tool-call budget when one is
    attached: a repair may not spend more tool calls than the run has.
    `start()` resets the per-session history and recalls the verified
    lessons of the current domain; `observe()` classifies, consults the
    policy, accumulates the diagnosis and either returns an action or
    escalates."""

    policy: RepairPolicy = field(default_factory=RepairPolicy)
    taxonomy: ErrorTaxonomy = field(default_factory=ErrorTaxonomy)
    lessons: LessonStore | None = None
    domain: str = "default"
    budget: Budget | None = None
    max_attempts: int | None = None
    _attempts: int = field(default=0, init=False, repr=False)
    _class_attempts: dict[ErrorClass, int] = field(
        default_factory=dict, init=False, repr=False
    )
    _history: list[Failure] = field(default_factory=list, init=False, repr=False)
    _tried: list[RepairAction] = field(default_factory=list, init=False, repr=False)
    _qid: str = field(default="", init=False, repr=False)

    def __post_init__(self) -> None:
        ceiling = self.policy.max_attempts
        if self.budget is not None:
            ceiling = min(ceiling, self.budget.max_tool_calls)
        if self.max_attempts is not None:
            ceiling = min(ceiling, self.max_attempts)
        self._ceiling: int = ceiling

    @property
    def ceiling(self) -> int:
        return self._ceiling

    @property
    def attempts(self) -> int:
        return self._attempts

    @property
    def history(self) -> tuple[Failure, ...]:
        return tuple(self._history)

    @property
    def tried(self) -> tuple[RepairAction, ...]:
        return tuple(self._tried)

    def start(self, *, qid: str = "") -> tuple[Lesson, ...]:
        """Begin a session. Session-scoped history starts empty; only
        verified, same-domain, unexpired lessons carry over."""
        self._attempts = 0
        self._class_attempts = {}
        self._history = []
        self._tried = []
        self._qid = qid
        if self.lessons is None:
            return ()
        return self.lessons.recall_domain(self.domain)

    def observe(self, failure: Failure) -> RepairDecision:
        classified = self.taxonomy.classify(failure)
        rule = self.policy.rule_for(classified.error_class)
        if not admissible(classified.source, self.policy.min_feedback):
            # Rank 0 is logged as a decision but consumes no attempt and
            # injects no instruction: a model's own "this is fixed" is
            # neither a diagnosis nor a completion verdict.
            return RepairDecision(
                rule.action,
                classified.error_class,
                classified.source,
                self._attempts,
                classified.rationale,
                failure.rule,
                "",
                False,
                "self_check 反馈不可驱动修复，也不构成完成判据；等待外部反馈",
            )

        attempt = self._attempts + 1
        class_attempts = self._class_attempts.get(classified.error_class, 0)
        reason = ""
        if rule.action == "escalate":
            reason = "预算类错误是硬边界，不重试"
        elif attempt > self._ceiling:
            reason = f"总重试上限 {self._ceiling} 已用尽"
        elif class_attempts + 1 > rule.max_attempts:
            reason = f"{classified.error_class} 类的重试上限 {rule.max_attempts} 已用尽"

        history = (*self._history, failure)
        if reason:
            handoff = escalate(
                classified,
                failures=history,
                tried=self.tried,
                domain=self.domain,
                qid=failure.qid or self._qid,
                reason=reason,
            )
            return RepairDecision(
                "escalate",
                classified.error_class,
                classified.source,
                self._attempts,
                classified.rationale,
                failure.rule,
                "",
                True,
                reason,
                handoff=handoff,
            )

        self._attempts = attempt
        self._class_attempts[classified.error_class] = class_attempts + 1
        self._history.append(failure)
        self._tried.append(rule.action)
        recalled = (
            self.lessons.recall(classified.error_class, self.domain)
            if self.lessons is not None
            else ()
        )
        hint = self._hint(failure, classified, rule, attempt, recalled)
        return RepairDecision(
            rule.action,
            classified.error_class,
            classified.source,
            attempt,
            classified.rationale,
            failure.rule,
            hint,
            True,
            rule.note,
            lesson_count=len(recalled),
        )

    def _hint(
        self,
        failure: Failure,
        classified: ClassifiedError,
        rule: RepairRule,
        attempt: int,
        recalled: tuple[Lesson, ...],
    ) -> str:
        """The next turn sees every earlier diagnosis, not just the last
        one. Re-send-only-the-latest-error is how a loop fixes one defect
        and reintroduces the previous one."""
        lines = [
            f"修复指令（第 {attempt} 次；错误类={classified.error_class}；"
            f"反馈来源={classified.source}）",
            f"  本轮诊断: {failure.render()}",
            f"  策略动作: {rule.action}（该类最多 {rule.max_attempts} 次）",
        ]
        if len(self._history) > 1:
            lines.append(f"  历史诊断 ({len(self._history) - 1}):")
            for index, prior in enumerate(self._history[:-1], start=1):
                lines.append(f"    {index}. {prior.render()}")
        if recalled:
            lines.append(f"  已验证教训 ({len(recalled)}):")
            for lesson in recalled:
                lines.append(f"    - {lesson.lesson}")
        lines.append("  要求: 按动作重写，不要重复上一轮语句；自评不构成完成判据。")
        return "\n".join(lines)

    def lesson_from_recovery(
        self,
        text: str,
        *,
        error_class: ErrorClass,
        qid: str = "",
        verified_by: str = "execution_truth",
    ) -> Lesson | None:
        """Write a project-level correction only after the caller has a
        verdict. The store re-checks `verified_by`, so a caller cannot
        promote a self-assessment by passing a different string here."""
        if self.lessons is None:
            return None
        lesson = Lesson(
            error_class,
            self.domain,
            qid or self._qid,
            text,
            verified_by,
            self.lessons.now().isoformat(),
        )
        self.lessons.record(lesson)
        return lesson


__all__ = [
    "DEFAULT_MAX_AGE_DAYS",
    "DEFAULT_RULES",
    "EXTREME_FACTOR",
    "FEEDBACK_RANK",
    "SUGGESTIONS",
    "UNIT_RATIO_FLOOR",
    "VERIFIED_SOURCES",
    "ClassifiedError",
    "ErrorClass",
    "ErrorTaxonomy",
    "Failure",
    "FeedbackSource",
    "Handoff",
    "Lesson",
    "LessonStore",
    "RepairAction",
    "RepairDecision",
    "RepairLoop",
    "RepairPolicy",
    "RepairRule",
    "admissible",
    "detect_result_anomalies",
    "escalate",
    "feedback_rank",
    "now_utc",
]
