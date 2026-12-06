"""Recovery is a ladder, not a retry loop.

ch06 puts bounded retry at the model adapter's HTTP boundary and ch21
puts classified repair at the tool-result boundary. Both answer one
question: what is the right next move for *one* observed failure. A long
task fails differently. Its 17th step times out, the session is cut,
and the upstream is throttling at the same time. Repeating the last
call is the cheapest move on the list, not the whole list.

This module is the production-side increment. Six levels, ordered by
what they cost, are selected from a table keyed by failure class:

    retry < backoff < checkpoint_resume < degrade < replan < escalate

Only the last two need a model. Everything up to `degrade` is a
deterministic decision over structured fields, which is the same
philosophy ch21's class-to-action table established: branching reads a
code, never prose. A level has its own attempt ceiling; spending it
promotes to the next level, and a successful recovery settles back to
the class's entry. An unbounded ladder would be a slower infinite loop.

Three invariants are inherited rather than reinvented:

* A checkpoint is a projection of the event log, not a second state
  file. Its boundary is the last complete event, the same edge ch05
  uses to re-dispatch a dangling tool call. `resume_from()` re-derives
  the checkpoint and refuses to continue when the log has moved.
* Degradation has a price and a label. Only optional mechanisms may be
  switched off; dry-plan, policy, grounding and the read-only gate are
  safety mechanisms and are not degradable. An answer produced under a
  degraded config carries the label, so availability is never mistaken
  for full quality.
* Recovery counts are derived from the existing event log. The ledger
  holds no running state of its own, exactly as ch15's trace does. A
  chronic failure is an alert over a rolling window of sessions, not a
  counter the orchestrator increments.

Reference shapes: claude-code's `withRetry` decision table and its
`FallbackTriggeredError` handoff (`src/services/api/withRetry.ts:52-55,
696-787`, `src/query.ts:893-950`), its JSONL parentUuid chain and
interruption detection (`src/utils/conversationRecovery.ts:204-224`),
and WrenAI's `should_propagate` / per-phase `ModelRetry`
(`sdk/wren-pydantic/src/wren_pydantic/_errors.py:42-100`). None of the
references ships a class-to-level ladder, an event-derived checkpoint
or a chronic-failure alert; those three are designed here.
"""

from __future__ import annotations

import functools
import hashlib
import json
import random
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Generic, Literal, ParamSpec, TypeVar, cast

import httpx

from agentdatum.errors import (
    RETRYABLE_STATUS,
    FatalError,
    RetryableError,
    RetryPolicy,
    backoff_delay,
    classify_exception,
    retry_after_seconds,
)
from agentdatum.planning import Plan, topological_order
from agentdatum.repair import (
    SUGGESTIONS,
    ClassifiedError,
    Handoff,
    escalate,
)
from agentdatum.session import Event, Session, SessionStore

P = ParamSpec("P")
T = TypeVar("T")

FailureClass = Literal[
    "transport_reset",
    "rate_limit",
    "timeout",
    "session_break",
    "upstream_overload",
    "budget_exhausted",
]
RecoveryLevel = Literal[
    "retry",
    "backoff",
    "checkpoint_resume",
    "degrade",
    "replan",
    "escalate",
]
RecoveryAction = RecoveryLevel
Strategy = Literal["ladder", "retry_all"]

LEVELS: tuple[RecoveryLevel, ...] = (
    "retry",
    "backoff",
    "checkpoint_resume",
    "degrade",
    "replan",
    "escalate",
)

# Rank doubles as the cost of one action: a retry spends a call, an
# escalation spends a person. Comparing two strategies on the sum of
# these ranks is a mechanism-track measure, not a latency measurement.
LEVEL_RANK: Mapping[RecoveryLevel, int] = MappingProxyType(
    {level: index + 1 for index, level in enumerate(LEVELS)}
)
LEVEL_ATTEMPTS: Mapping[RecoveryLevel, int] = MappingProxyType(
    {
        "retry": 1,
        "backoff": 3,
        "checkpoint_resume": 1,
        "degrade": 1,
        "replan": 1,
        "escalate": 0,
    }
)
MAX_ACTIONS = 8

# The sixth class is the terminal one. Budget exhaustion is the common
# case, but a fatal contract or auth error lands here too: the correct
# action is identical — no retry, straight to a handoff. ch21's `budget`
# rule (`max_attempts=0`) is the same exit one layer down.
FAILURE_CLASSES: tuple[FailureClass, ...] = (
    "transport_reset",
    "rate_limit",
    "timeout",
    "session_break",
    "upstream_overload",
    "budget_exhausted",
)

RECOVERY_SUGGESTIONS: Mapping[FailureClass, str] = MappingProxyType(
    {
        "transport_reset": "检查模型端点与连接池的瞬时重置；连续出现时排查代理与网关",
        "rate_limit": "按 Retry-After 与限流窗口核算并发；把反复限流归入容量规划",
        "timeout": "把反复出现的超时归因到扫描范围与过滤条件下推，交由语义模型 CI 复核",
        "session_break": "检查宿主进程的中断与重派发路径；频繁中断属于部署问题",
        "upstream_overload": "核对上游容量与降级档位；长期依赖降级说明容量不足",
        "budget_exhausted": "调高预算或拆分任务由人决定；不要在预算耗尽后继续重试",
    }
)


def _promote(level: RecoveryLevel) -> RecoveryLevel:
    index = LEVELS.index(level)
    return LEVELS[min(index + 1, len(LEVELS) - 1)]


# ---------------------------------------------------------------------------
# Observed faults
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Fault:
    """A runtime fault with the fields the ladder is allowed to read.

    `kind` drives the table lookup; `origin` and `code` are the stage's
    own names and are carried into the event log for auditing. The
    message is for a person, never for branching — the same rule ch21
    applies to `Failure`. `retry_after` is the only timing input the
    backoff level accepts, and it may be absent.
    """

    kind: FailureClass
    origin: str
    code: str
    message: str
    retry_after: float | None = None
    qid: str = ""

    def render(self) -> str:
        suffix = f" retry_after={self.retry_after}" if self.retry_after else ""
        return f"[{self.origin}] {self.kind}/{self.code}: {self.message}{suffix}"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "origin": self.origin,
            "code": self.code,
            "message": self.message,
            "retry_after": self.retry_after,
            "qid": self.qid,
        }

    @classmethod
    def from_dict(cls, rec: Mapping[str, object]) -> Fault:
        raw_after = rec.get("retry_after")
        after = (
            float(cast(str | float | int, raw_after)) if raw_after is not None else None
        )
        return cls(
            kind=cast(FailureClass, str(rec["kind"])),
            origin=str(rec.get("origin", "")),
            code=str(rec.get("code", "")),
            message=str(rec.get("message", "")),
            retry_after=after,
            qid=str(rec.get("qid", "")),
        )

    @classmethod
    def from_exception(
        cls, exc: BaseException, *, origin: str = "model", qid: str = ""
    ) -> Fault:
        """Classify an exception by its type and, for HTTP, its status.

        The status set is the adapter's `RETRYABLE_STATUS`, so its retry
        decision and the ladder's entry level read the same table and
        cannot disagree about which statuses are transient. An
        unknown shape is sent to the terminal class rather than guessed
        as transient: an unclassified fault must not quietly earn a
        retry.
        """
        message = str(exc)
        if isinstance(exc, KeyboardInterrupt):
            return cls("session_break", origin, "interrupted", message, qid=qid)
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            after = retry_after_seconds(exc)
            if status == 429:
                return cls("rate_limit", origin, f"http_{status}", message, after, qid)
            if status in (408, 504):
                return cls("timeout", origin, f"http_{status}", message, after, qid)
            if status in RETRYABLE_STATUS:
                return cls(
                    "upstream_overload", origin, f"http_{status}", message, after, qid
                )
            return cls("budget_exhausted", origin, f"http_{status}", message, qid=qid)
        if isinstance(exc, httpx.TimeoutException):
            return cls("timeout", origin, "read_timeout", message, qid=qid)
        if isinstance(exc, httpx.TransportError):
            return cls("transport_reset", origin, "transport", message, qid=qid)
        if isinstance(exc, FatalError):
            return cls("budget_exhausted", origin, "fatal", message, qid=qid)
        return cls("budget_exhausted", origin, type(exc).__name__, message, qid=qid)


# ---------------------------------------------------------------------------
# The ladder
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LadderRule:
    """One class's entry level and its ceiling at that level.

    `budget_exhausted` has `max_attempts=0`, so its first observation
    goes straight to escalation. Every other class starts cheaper and
    can only get more expensive as attempts are spent.
    """

    entry: RecoveryLevel
    max_attempts: int
    note: str


DEFAULT_LADDER: Mapping[FailureClass, LadderRule] = MappingProxyType(
    {
        "transport_reset": LadderRule(
            "retry", 1, "一次连接重置可以立即重做；重复出现就换更贵的动作"
        ),
        "rate_limit": LadderRule(
            "backoff", 3, "服务端给出的等待优先于立即重试；三次之后不再等"
        ),
        "timeout": LadderRule(
            "backoff", 2, "短超时可等；反复超时要回到事件边界而不是一直等"
        ),
        "session_break": LadderRule(
            "checkpoint_resume", 1, "会话已断，重做上一步没有意义；从完整事件边界续跑"
        ),
        "upstream_overload": LadderRule(
            "degrade", 1, "上游持续过载时保可用性，关掉可选机制并标注答案"
        ),
        "budget_exhausted": LadderRule(
            "escalate", 0, "预算与终局失败没有重试价值，直接交人工"
        ),
    }
)


@dataclass(frozen=True)
class RecoveryDecision:
    """One selected level, with every field needed to audit it later."""

    failure_class: FailureClass
    level: RecoveryLevel
    action: RecoveryAction
    attempt: int
    ceiling: int
    reason: str
    rule: str
    cost: int
    promoted_from: RecoveryLevel | None = None
    retry_after: float | None = None

    def event_payload(self) -> dict[str, object]:
        return {
            "failure_class": self.failure_class,
            "level": self.level,
            "action": self.action,
            "attempt": self.attempt,
            "ceiling": self.ceiling,
            "reason": self.reason,
            "rule": self.rule,
            "cost": self.cost,
            "promoted_from": self.promoted_from,
            "retry_after": self.retry_after,
        }

    def render(self) -> str:
        moved = f" promoted_from={self.promoted_from}" if self.promoted_from else ""
        return (
            f"  class={self.failure_class} level={self.level} "
            f"attempt={self.attempt}/{self.ceiling} cost={self.cost} "
            f"reason={self.reason}{moved}"
        )


class RecoveryLadder:
    """Class -> level, with promotion and settling.

    Position and attempts are per failure class, so a rate-limited
    session does not consume the retry budget of an independent timeout.
    A successful `settle()` drops the position back to the entry: the
    ladder is a response to a *run* of failures, not a permanent
    promotion of the whole system.
    """

    def __init__(
        self, rules: Mapping[FailureClass, LadderRule] = DEFAULT_LADDER
    ) -> None:
        if set(rules) != set(FAILURE_CLASSES):
            raise ValueError("the ladder table must cover all six failure classes")
        self._rules: Mapping[FailureClass, LadderRule] = MappingProxyType(dict(rules))
        self._position: dict[FailureClass, RecoveryLevel] = {}
        self._attempts: dict[FailureClass, int] = {}

    def rule_for(self, failure_class: FailureClass) -> LadderRule:
        return self._rules[failure_class]

    def position(self, failure_class: FailureClass) -> RecoveryLevel:
        return self._position.get(failure_class, self._rules[failure_class].entry)

    def attempts(self, failure_class: FailureClass) -> int:
        return self._attempts.get(failure_class, 0)

    def settle(self, failure_class: FailureClass) -> None:
        self._position.pop(failure_class, None)
        self._attempts.pop(failure_class, None)

    def observe(self, fault: Fault) -> RecoveryDecision:
        rule = self._rules[fault.kind]
        position = self.position(fault.kind)
        used = self.attempts(fault.kind)
        ceiling = (
            rule.max_attempts if position == rule.entry else LEVEL_ATTEMPTS[position]
        )
        promoted_from: RecoveryLevel | None = None
        if position == "escalate" or rule.max_attempts == 0:
            # A terminal class, or a class that has already climbed to
            # the top. No attempt is spent: escalation is an exit.
            position = "escalate"
            reason = "hard_stop" if rule.max_attempts == 0 else "ladder_exhausted"
            ceiling = 0
            attempt = used + 1
        elif used >= ceiling:
            promoted_from = position
            position = _promote(position)
            used = 0
            ceiling = LEVEL_ATTEMPTS[position]
            reason = "level_ceiling"
            attempt = 1
            self._position[fault.kind] = position
        else:
            reason = "entry" if position == rule.entry else "in_level"
            attempt = used + 1
        self._attempts[fault.kind] = used + 1 if position != "escalate" else used
        return RecoveryDecision(
            fault.kind,
            position,
            position,
            attempt,
            ceiling,
            reason,
            f"ladder/{fault.kind}/{rule.entry}",
            LEVEL_RANK[position],
            promoted_from,
            fault.retry_after,
        )


# ---------------------------------------------------------------------------
# Backoff, as a decorator over ch06's policy
# ---------------------------------------------------------------------------


def backoff(
    *,
    policy: RetryPolicy | None = None,
    sleep: Callable[[float], None] | None = None,
    rng: Callable[[], float] = random.random,
    on_retry: Callable[[int, float, BaseException], None] | None = None,
) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Retry a callable under the existing retry policy, written as a decorator.

    `call_with_retry` already implements this behaviour as a function;
    the decorator is the shape a service wants at its boundary, where
    an existing function is recovered without rewriting its callers.
    Both paths share `backoff_delay`, `retry_after_seconds` and
    `classify_exception`, so a Retry-After header and the delay cap
    cannot differ between the two forms. Only retryable exceptions are
    repeated; fatal and observable ones spend a single call.
    """

    def decorate(fn: Callable[P, T]) -> Callable[P, T]:
        @functools.wraps(fn)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
            effective = policy or RetryPolicy()
            sleep_fn = sleep if sleep is not None else time.sleep
            attempts = effective.max_retries + 1
            for attempt in range(1, attempts + 1):
                try:
                    return fn(*args, **kwargs)
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    if attempt >= attempts or not issubclass(
                        classify_exception(exc), RetryableError
                    ):
                        raise
                    delay = backoff_delay(
                        attempt,
                        policy=effective,
                        retry_after=retry_after_seconds(exc),
                        rng=rng,
                    )
                    if on_retry is not None:
                        on_retry(attempt, delay, exc)
                    sleep_fn(delay)
            raise AssertionError("backoff loop must return or raise")

        return wrapped

    return decorate


# ---------------------------------------------------------------------------
# Checkpoints: projections of the event log
# ---------------------------------------------------------------------------


class CheckpointError(Exception):
    """A checkpoint that cannot be trusted: a torn, moved or stale log."""


def _fingerprint(step_id: str, answer: str | None) -> str:
    # Same 16-hex-digit shape as ch15's result_hash. A step's answer is
    # the whole artifact here; the row multiset behind it lives in the
    # step's own session and is not copied into the orchestrator log.
    body = json.dumps(
        {"step_id": step_id, "answer": answer or ""},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def _complete_boundary(events: Sequence[Event]) -> int:
    """The seq of the last event that left no dangling tool call.

    A crash between `tool_called` and `tool_result` is not a completed
    fact. The session resume re-dispatches exactly that dangling call; the
    checkpoint must stop at the same edge, or it would claim a step
    finished when only its call was written.
    """
    if not events:
        raise CheckpointError("empty event log")
    open_calls = 0
    boundary = events[0].seq
    for event in events:
        if event.kind == "tool_called":
            open_calls += 1
        elif event.kind == "tool_result":
            open_calls = max(0, open_calls - 1)
        if open_calls == 0:
            boundary = event.seq
    return boundary


def _finished_steps(
    events: Sequence[Event], *, upto: int | None = None
) -> dict[str, tuple[str, str]]:
    """Fold `step_done` events into (answer, stop reason) per step.

    A later ok=False retracts an earlier success: a local replan rewrites
    a failed step and its descendants, so that step must be walked again.
    One fold is shared by `checkpoint()` and `resume_from()` — two readings
    of the same log cannot disagree about which steps are finished.
    """
    finished: dict[str, tuple[str, str]] = {}
    for event in events:
        if event.kind != "step_done":
            continue
        if upto is not None and event.seq > upto:
            continue
        step_id = str(event.payload["step_id"])
        if not event.payload.get("ok"):
            finished.pop(step_id, None)
            continue
        answer = event.payload.get("answer")
        finished[step_id] = (
            str(answer) if answer is not None else "",
            str(event.payload.get("stopped", "answered")),
        )
    return finished


@dataclass(frozen=True)
class StepMark:
    step_id: str
    fingerprint: str
    stopped: str

    def to_dict(self) -> dict[str, object]:
        return {
            "step_id": self.step_id,
            "fingerprint": self.fingerprint,
            "stopped": self.stopped,
        }


@dataclass(frozen=True)
class Checkpoint:
    """A derived value, never a file of its own.

    `event_seq` is the last complete event; `completed` carries only a
    fingerprint of each finished step's answer, not the answer text.
    `digest` lets `resume_from()` detect a log that moved after the
    checkpoint was taken.
    """

    session_id: str
    plan_version: int
    event_seq: int
    completed: tuple[StepMark, ...]
    pending: tuple[str, ...]
    digest: str

    def event_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "plan_version": self.plan_version,
            "event_seq": self.event_seq,
            "completed": [mark.to_dict() for mark in self.completed],
            "pending": list(self.pending),
            "digest": self.digest,
        }

    def render(self) -> str:
        done = ",".join(mark.step_id for mark in self.completed) or "-"
        todo = ",".join(self.pending) or "-"
        return (
            f"  event_seq={self.event_seq} plan_v{self.plan_version} "
            f"completed=[{done}] pending=[{todo}] digest={self.digest}"
        )


def checkpoint(session_id: str, plan: Plan, events: Sequence[Event]) -> Checkpoint:
    """Derive a checkpoint from plan events and the log's last edge.

    The finished set comes from one fold of `step_done` events, shared
    with `resume_from()`. The digest covers the boundary and the answer
    values, so appending a single event after this call is detectable.
    """
    if not events:
        raise CheckpointError("empty event log")
    created = [event for event in events if event.kind == "plan_created"]
    if not created:
        raise CheckpointError("no plan_created event in the log")
    recorded = created[-1].payload.get("plan")
    if not isinstance(recorded, dict) or "steps" not in recorded:
        raise CheckpointError("plan_created carries no plan object")
    version = int(recorded.get("version", plan.version))
    if version != plan.version:
        raise CheckpointError(
            f"plan version mismatch: log={version} resume={plan.version}"
        )
    finished = _finished_steps(events)
    order = topological_order(plan)
    if order is None:
        raise CheckpointError("plan is cyclic")
    completed = tuple(
        StepMark(
            step.id,
            _fingerprint(step.id, finished[step.id][0]),
            finished[step.id][1],
        )
        for step in order
        if step.id in finished
    )
    pending = tuple(step.id for step in order if step.id not in finished)
    event_seq = _complete_boundary(events)
    body = {
        "session_id": session_id,
        "plan_version": version,
        "event_seq": event_seq,
        "completed": [mark.to_dict() for mark in completed],
        "answers": {sid: text for sid, (text, _) in finished.items()},
    }
    digest = hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    return Checkpoint(session_id, version, event_seq, completed, pending, digest)


@dataclass(frozen=True)
class Resumption:
    """What the executor needs to continue, all read back from the log."""

    checkpoint_ref: Checkpoint
    answers: Mapping[str, str]
    steps_to_run: tuple[str, ...]
    replayed_events: int
    idempotent: bool

    def render(self) -> str:
        todo = ",".join(self.steps_to_run) or "-"
        return (
            f"  replayed={self.replayed_events} steps_to_run=[{todo}] "
            f"idempotent={self.idempotent}"
        )


def resume_from(cp: Checkpoint, plan: Plan, events: Sequence[Event]) -> Resumption:
    """Re-derive the checkpoint before using it.

    The comparison is the whole point of a derived checkpoint: if the
    log gained an event after the checkpoint was taken, the old value
    describes a state that no longer exists. Refusing to continue is
    cheaper than resuming from a half-written step.
    """
    current = checkpoint(cp.session_id, plan, events)
    if current.digest != cp.digest:
        raise CheckpointError(f"stale checkpoint: {cp.digest} != {current.digest}")
    finished = _finished_steps(events, upto=cp.event_seq)
    answers = {sid: text for sid, (text, _) in finished.items()}
    return Resumption(
        cp,
        MappingProxyType(answers),
        current.pending,
        sum(event.seq <= cp.event_seq for event in events),
        True,  # analysis is read-only; a write path needs an explicit key
    )


# ---------------------------------------------------------------------------
# Degradation
# ---------------------------------------------------------------------------


class DegradeError(Exception):
    """A requested degradation would remove a safety mechanism."""


# Only optional mechanisms may be switched off. dry-plan, policy,
# grounding, the read-only gate and the budget are what makes an answer
# trustworthy; switching any of them off to keep the service up would
# turn a visible outage into a silent wrong answer.
SAFE_TO_DISABLE = frozenset(
    {"subagent_fanout", "lane_b", "embedding_retrieval", "extended_context"}
)
PROTECTED_MECHANISMS = frozenset(
    {"dry_plan", "policy", "grounding", "read_only", "budget"}
)


@dataclass(frozen=True)
class DegradeStep:
    level: int
    disabled: tuple[str, ...]
    parallelism: int
    note: str


DEGRADE_STEPS: tuple[DegradeStep, ...] = (
    DegradeStep(
        1,
        ("subagent_fanout",),
        1,
        "子 Agent 扇出改串行：慢，但不再共享连接与并发额度",
    ),
    DegradeStep(
        2,
        ("subagent_fanout", "lane_b", "embedding_retrieval"),
        1,
        "进一步关掉语义 SQL 通路与嵌入检索：只保留意图通路与词法回退",
    ),
    DegradeStep(
        3,
        ("subagent_fanout", "lane_b", "embedding_retrieval", "extended_context"),
        1,
        "只装配最小上下文：可用，但答案质量与覆盖面明显下降",
    ),
)


@dataclass(frozen=True)
class DegradedConfig:
    reason: str
    level: int
    disabled: tuple[str, ...]
    parallelism: int
    label: str
    note: str

    def event_payload(self) -> dict[str, object]:
        return {
            "reason": self.reason,
            "level": self.level,
            "disabled": list(self.disabled),
            "parallelism": self.parallelism,
            "label": self.label,
            "note": self.note,
        }

    def annotate(self, answer: str) -> str:
        """Prefix the label without touching a number in the answer.

        The label is an availability statement, not a caliber: adding
        it must not change the claims grounding already checked, so the
        original text is kept verbatim after the first line.
        """
        return f"{self.label}\n{answer}"

    def render(self) -> str:
        return (
            f"  level={self.level} parallelism={self.parallelism} "
            f"disabled={','.join(self.disabled)} label={self.label}"
        )


def degrade(
    reason: str,
    *,
    level: int = 1,
    disabled: Sequence[str] | None = None,
) -> DegradedConfig:
    """Select a degradation rung and return the config that labels it.

    `disabled` lets a caller request an explicit set of switches. Both
    that set and the rung's default set pass the same check: a named
    safety mechanism is refused at construction time. The caller cannot
    ask for `dry_plan=off` and get a config that silently removes the
    check; the refusal is explicit and carries the name.
    """
    if level < 1 or level > len(DEGRADE_STEPS):
        raise DegradeError(f"unknown degradation level: {level}")
    step = DEGRADE_STEPS[level - 1]
    requested = tuple(disabled) if disabled is not None else step.disabled
    offending = sorted(set(requested) & PROTECTED_MECHANISMS)
    if offending:
        raise DegradeError(f"safety mechanism cannot be degraded: {offending}")
    unknown = sorted(set(requested) - SAFE_TO_DISABLE)
    if unknown:
        raise DegradeError(f"unknown mechanism: {unknown}")
    label = f"[degraded: level={level} reason={reason}]"
    return DegradedConfig(reason, level, requested, step.parallelism, label, step.note)


LANE_B_TOOL = "semantic_sql_query"


def degraded_tools(config: DegradedConfig, names: Sequence[str]) -> tuple[str, ...]:
    """Project a tool face onto one degradation rung.

    Only lane B owns a registry entry. The other switches change fan-out
    concurrency or context assembly, neither of which registers a tool,
    so projecting them here would invent an entry that does not exist.
    The projection is pure: the caller builds the reduced face with
    `ToolRegistry.subset()`, which keeps the same handlers and spec
    objects, so the contract pipeline itself is unchanged.
    """
    if "lane_b" in config.disabled:
        return tuple(name for name in names if name != LANE_B_TOOL)
    return tuple(names)


# ---------------------------------------------------------------------------
# The derived ledger and chronic-failure alerts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecoveryRecord:
    session_id: str
    failure_class: str
    action: str
    source: str
    ts: str
    seq: int


@dataclass(frozen=True)
class ChronicFailureAlert:
    task: str
    failure_class: str
    count: int
    threshold: int
    window: int
    sessions: tuple[str, ...]
    suggestion: str

    def render(self) -> str:
        return (
            f"[chronic] {self.failure_class}: {self.count} recoveries in the last "
            f"{self.window} sessions (threshold {self.threshold})\n"
            f"  sessions: {', '.join(self.sessions)}\n"
            f"  action: {self.suggestion}"
        )


_ALL_SUGGESTIONS: Mapping[str, str] = MappingProxyType(
    {**RECOVERY_SUGGESTIONS, **SUGGESTIONS}
)


def _suggestion_for(failure_class: str) -> str:
    base = _ALL_SUGGESTIONS.get(failure_class, "复核该类失败的执行轨迹")
    return f"{base}；升级为工程问题，交由 ch29 的语义模型 CI 复核"


class RecoveryLedger:
    """Recovery counts folded out of existing session logs.

    `repair_attempt` (ch21) and `recovery_action` (this chapter) are
    both recovery facts. Reading both means a session recorded under an
    older schema still contributes to a chronic-failure alert, and no
    second counter is written anywhere at runtime.
    """

    def __init__(
        self,
        records: Sequence[RecoveryRecord],
        sessions: Sequence[str] = (),
    ) -> None:
        self._records = tuple(records)
        # A rolling window is over tasks, not over failures. A session
        # with no recovery at all still belongs in the denominator, or
        # twenty healthy tasks would collapse into the one that failed.
        self._sessions = tuple(sessions)

    @property
    def records(self) -> tuple[RecoveryRecord, ...]:
        return self._records

    @classmethod
    def from_sessions(cls, store: SessionStore) -> RecoveryLedger:
        root: Path = store.root
        found: list[RecoveryRecord] = []
        seen: dict[str, tuple[str, int]] = {}
        for path in sorted(root.glob("*.jsonl")):
            session_id = path.stem
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                event = Event.from_dict(json.loads(line))
                key = (event.ts, event.seq)
                if session_id not in seen or key > seen[session_id]:
                    seen[session_id] = key
                record = cls._record_from(session_id, event)
                if record is not None:
                    found.append(record)
        ordered = sorted(seen, key=lambda sid: (seen[sid], sid))
        return cls(tuple(found), tuple(ordered))

    @staticmethod
    def _record_from(session_id: str, event: Event) -> RecoveryRecord | None:
        payload = event.payload
        if event.kind == "recovery_action":
            return RecoveryRecord(
                session_id,
                str(payload["failure_class"]),
                str(payload["action"]),
                "recovery_action",
                event.ts,
                event.seq,
            )
        if event.kind == "recovery_escalated":
            return RecoveryRecord(
                session_id,
                str(payload.get("failure_class", "budget_exhausted")),
                "escalate",
                "recovery_escalated",
                event.ts,
                event.seq,
            )
        if event.kind == "repair_attempt":
            return RecoveryRecord(
                session_id,
                str(payload.get("error_class", "unknown")),
                str(payload.get("action", "repair")),
                "repair_attempt",
                event.ts,
                event.seq,
            )
        return None

    def sessions(self) -> tuple[str, ...]:
        """Every session seen, ordered by its last event timestamp.

        Wall time is metadata, but ordering by it is what a rolling
        window means; step_clock makes that order deterministic in the
        mechanism track. A tie is broken by session id so two runs of
        the same fixture cannot swap positions. Sessions with no
        recovery record are included here and simply contribute zero
        hits to `alerts()`.
        """
        return self._sessions

    def alerts(self, *, threshold: int, window: int) -> tuple[ChronicFailureAlert, ...]:
        """Flag a class whose recoveries exceed a rolling-window ceiling.

        One recovery in twenty sessions is resilience; ten is a defect
        the ladder is hiding. Only the last `window` sessions count, so
        an old burst does not keep an alert on the report forever.
        """
        if threshold < 1 or window < 1:
            raise ValueError("threshold and window must be positive")
        recent = set(self.sessions()[-window:])
        counts: dict[str, list[str]] = {}
        for record in self._records:
            if record.session_id in recent:
                counts.setdefault(record.failure_class, []).append(record.session_id)
        alerts: list[ChronicFailureAlert] = []
        for failure_class, hits in sorted(counts.items()):
            if len(hits) < threshold:
                continue
            alerts.append(
                ChronicFailureAlert(
                    "*",  # chronic failure is a class-level, cross-task finding
                    failure_class,
                    len(hits),
                    threshold,
                    window,
                    tuple(sorted(set(hits))),
                    _suggestion_for(failure_class),
                )
            )
        return tuple(alerts)

    def render_report(self, *, threshold: int, window: int) -> str:
        alerts = self.alerts(threshold=threshold, window=window)
        recent = set(self.sessions()[-window:])
        lines: list[str] = []
        # The alert is deliberately first: an operator who reads
        # one line must see the chronic finding before the green counts.
        for alert in alerts:
            lines.append(alert.render())
        lines.append(f"recovery report: sessions={len(self.sessions())}")
        lines.append(
            f"  acute recoveries in window: "
            f"{sum(1 for r in self._records if r.session_id in recent)}"
        )
        lines.append(f"  chronic alerts: {len(alerts)}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Fault injection and the orchestrator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FaultCase:
    """One injected fault and the actions that would clear it.

    `clears` maps an action to the number of applications after which
    the fault disappears. An empty mapping means it never clears. A
    strategy that only produces `retry` therefore cannot clear a case
    whose `clears` has no `retry` key — that is the mechanism-track
    statement of "all retry is all luck", not a claim about a real
    endpoint's behaviour.
    """

    name: str
    fault: Fault
    clears: Mapping[str, int]
    note: str


def _fault(kind: FailureClass, origin: str, code: str, message: str) -> Fault:
    return Fault(
        kind, origin, code, message, retry_after=1.0 if kind == "rate_limit" else None
    )


FAULT_MATRIX: tuple[FaultCase, ...] = (
    FaultCase(
        "transport_reset",
        _fault("transport_reset", "model", "connection_reset", "连接被网关重置"),
        MappingProxyType({"retry": 1}),
        "一次瞬时重置；立即重做即可",
    ),
    FaultCase(
        "rate_limit",
        _fault("rate_limit", "model", "http_429", "上游限流，附 Retry-After"),
        MappingProxyType({"backoff": 2}),
        "必须等待到窗口；立即重试不会改变 429",
    ),
    FaultCase(
        "timeout",
        _fault("timeout", "tool", "engine_timeout", "第 17 步查询超时"),
        MappingProxyType({"backoff": 1, "checkpoint_resume": 1}),
        "短等待或回到事件边界都可继续",
    ),
    FaultCase(
        "session_break",
        _fault("session_break", "host", "interrupted", "会话在事件边界被切断"),
        MappingProxyType({"checkpoint_resume": 1}),
        "重做上一步无意义；从最后完整事件续跑",
    ),
    FaultCase(
        "upstream_overload",
        _fault("upstream_overload", "model", "http_529", "上游持续过载"),
        MappingProxyType({"degrade": 1}),
        "只能降级保可用性，答案必须带标注",
    ),
    FaultCase(
        "budget_exhausted",
        _fault("budget_exhausted", "budget", "max_tool_calls", "预算已耗尽"),
        MappingProxyType({}),
        "终局失败；正确动作是升级而不是继续重试",
    ),
)


class FaultInjector:
    """Deterministic fault state for the mechanism track.

    No endpoint is broken and no process is killed. The injector says
    whether a fault is still active after the actions applied so far,
    which is enough to compare two recovery strategies on identical
    inputs.
    """

    def __init__(self, case: FaultCase) -> None:
        self._case = case
        self._applied: dict[str, int] = {}

    def apply(self, action: RecoveryAction) -> None:
        self._applied[action] = self._applied.get(action, 0) + 1

    def active(self) -> bool:
        return all(
            self._applied.get(action, 0) < needed
            for action, needed in self._case.clears.items()
        )

    @property
    def applied(self) -> Mapping[str, int]:
        return MappingProxyType(dict(self._applied))


@dataclass(frozen=True)
class RecoveryOutcome(Generic[T]):
    value: T | None
    recovered: bool
    escalated: bool
    actions: tuple[RecoveryDecision, ...]
    degraded: DegradedConfig | None
    handoff: Handoff | None
    cost: int
    steps: int
    waits: tuple[float, ...]

    def render(self) -> str:
        state = (
            "recovered"
            if self.recovered
            else "escalated"
            if self.escalated
            else "unrecovered"
        )
        last = self.actions[-1].level if self.actions else "-"
        return (
            f"  {state:<11} steps={self.steps} cost={self.cost} "
            f"last={last} degraded={self.degraded is not None} "
            f"waits={len(self.waits)}"
        )


class RecoveryRunner:
    """Drive one operation through the ladder under injected faults.

    The runner writes decisions into the same append-only `Session`
    every other chapter uses. It does not own a second ledger, does not
    touch the agent's loop body, and stops after `max_actions` even when
    a fault never clears — the termination condition a recovery ladder
    must have.
    """

    def __init__(
        self,
        *,
        session: Session,
        session_id: str,
        strategy: Strategy = "ladder",
        ladder: RecoveryLadder | None = None,
        sleep: Callable[[float], None] | None = None,
        rng: Callable[[], float] = random.random,
        on_degrade: Callable[[DegradedConfig], None] | None = None,
        on_resume: Callable[[], None] | None = None,
        on_replan: Callable[[], None] | None = None,
        max_actions: int = MAX_ACTIONS,
    ) -> None:
        self._session = session
        self._session_id = session_id
        self._strategy = strategy
        self._ladder = ladder or RecoveryLadder()
        self._sleep = sleep if sleep is not None else time.sleep
        self._rng = rng
        self._on_degrade = on_degrade
        self._on_resume = on_resume
        self._on_replan = on_replan
        self._max_actions = max_actions

    def _decide(self, fault: Fault) -> RecoveryDecision:
        if self._strategy == "retry_all":
            return RecoveryDecision(
                fault.kind,
                "retry",
                "retry",
                1,
                0,
                "retry_only",
                "strategy/retry_all",
                LEVEL_RANK["retry"],
                None,
                fault.retry_after,
            )
        return self._ladder.observe(fault)

    def _effect(self, decision: RecoveryDecision, waits: list[float]) -> float:
        """Apply the level's deterministic side effect; return its delay.

        `backoff` is the only level that waits. ch06's cap keeps a
        Retry-After of hours from parking a task forever; claude-code
        lets the server directive bypass its cap, a difference stated
        in the chapter's comparison table rather than copied here.
        """
        if decision.level != "backoff":
            return 0.0
        policy = RetryPolicy()
        delay = backoff_delay(
            decision.attempt,
            policy=policy,
            retry_after=decision.retry_after,
            rng=self._rng,
        )
        self._sleep(delay)
        waits.append(delay)
        return delay

    def run(self, operation: Callable[[], T], case: FaultCase) -> RecoveryOutcome[T]:
        injector = FaultInjector(case)
        actions: list[RecoveryDecision] = []
        waits: list[float] = []
        cost = 0
        config: DegradedConfig | None = None
        self._session.append(
            "recovery_started",
            {
                "session_id": self._session_id,
                "failure_class": case.fault.kind,
                "origin": case.fault.origin,
                "code": case.fault.code,
                "strategy": self._strategy,
                "entry": self._ladder.rule_for(case.fault.kind).entry,
            },
        )
        for _ in range(self._max_actions):
            if not injector.active():
                value = operation()
                self._session.append(
                    "recovery_settled",
                    {
                        "session_id": self._session_id,
                        "failure_class": case.fault.kind,
                        "recovered": True,
                        "actions": len(actions),
                    },
                )
                self._ladder.settle(case.fault.kind)
                return RecoveryOutcome(
                    value,
                    True,
                    False,
                    tuple(actions),
                    config,
                    None,
                    cost,
                    len(actions),
                    tuple(waits),
                )
            decision = self._decide(case.fault)
            actions.append(decision)
            cost += decision.cost
            self._session.append("recovery_action", decision.event_payload())
            injector.apply(decision.action)
            if decision.level == "escalate":
                diagnosis = ClassifiedError(
                    "budget", "execution", case.fault.code, f"ladder/{case.fault.kind}"
                )
                handoff = escalate(
                    diagnosis,
                    reason=f"{case.fault.kind} recovery exhausted",
                    qid=case.fault.qid,
                    suggestion=RECOVERY_SUGGESTIONS[case.fault.kind],
                )
                self._session.append(
                    "recovery_escalated",
                    {
                        "session_id": self._session_id,
                        "failure_class": case.fault.kind,
                        "reason": handoff.reason,
                        "suggestion": handoff.suggestion,
                    },
                )
                return RecoveryOutcome(
                    None,
                    False,
                    True,
                    tuple(actions),
                    config,
                    handoff,
                    cost,
                    len(actions),
                    tuple(waits),
                )
            self._effect(decision, waits)
            if decision.level == "checkpoint_resume" and self._on_resume:
                self._on_resume()
            elif decision.level == "degrade":
                config = degrade(case.fault.code, level=1)
                self._session.append("degraded", config.event_payload())
                if self._on_degrade:
                    self._on_degrade(config)
            elif decision.level == "replan" and self._on_replan:
                self._on_replan()
        self._session.append(
            "recovery_settled",
            {
                "session_id": self._session_id,
                "failure_class": case.fault.kind,
                "recovered": False,
                "actions": len(actions),
            },
        )
        return RecoveryOutcome(
            None,
            False,
            False,
            tuple(actions),
            config,
            None,
            cost,
            len(actions),
            tuple(waits),
        )


__all__ = [
    "DEFAULT_LADDER",
    "DEGRADE_STEPS",
    "FAULT_MATRIX",
    "LANE_B_TOOL",
    "FAILURE_CLASSES",
    "LEVELS",
    "LEVEL_ATTEMPTS",
    "LEVEL_RANK",
    "MAX_ACTIONS",
    "PROTECTED_MECHANISMS",
    "RECOVERY_SUGGESTIONS",
    "SAFE_TO_DISABLE",
    "Checkpoint",
    "CheckpointError",
    "ChronicFailureAlert",
    "DegradeError",
    "DegradeStep",
    "DegradedConfig",
    "Fault",
    "FaultCase",
    "FaultInjector",
    "LadderRule",
    "RecoveryDecision",
    "RecoveryLadder",
    "RecoveryLedger",
    "RecoveryOutcome",
    "RecoveryRecord",
    "RecoveryRunner",
    "Resumption",
    "StepMark",
    "Strategy",
    "backoff",
    "checkpoint",
    "degrade",
    "degraded_tools",
    "resume_from",
]
