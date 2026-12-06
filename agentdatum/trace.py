"""Observability is another reader of the event log, not another log.

A run already writes one append-only stream of facts. Replay (ch05)
folds it into the state the loop needs; a trace folds the same stream
into the shape a person needs to answer "where did this run go wrong".
Both are projections. Neither is written at runtime.

Every Span below is derived: its boundaries come from a pair of events,
its duration from the two timestamps those events already carry, its
tokens from budget_updated, its error from tool_result. Consequently a
trace built while the process is alive and one built months later from
the JSONL file are the same object — the input is the same sequence.

The one runtime entry here is span(), a context manager for host work
that has no events of its own. It appends two events to the SAME log;
it does not open a second sink, keep an in-flight span tree, or record
a duration. A second copy of the truth is the thing that drifts.

Names and attribute keys take the vocabulary of the OpenTelemetry GenAI
semantic conventions (gen_ai.operation.name, gen_ai.tool.name,
gen_ai.usage.*), as a subset as of 2026-11. This is not a conforming
SDK implementation: the standard is still evolving and this module has
no exporter, no sampling, and no distributed context propagation.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from agentdatum.model import extract_sql
from agentdatum.session import Event, Session, SessionStore

if TYPE_CHECKING:
    from agentdatum.governance import EnforcedRedaction

# `step` is a loop turn. A plan walk is a different shape: plan_created
# opens a plan span and step_started/step_done pair by step_id, so the
# two kinds of "step" never collide.
SpanKind = Literal[
    "session",
    "step",
    "chat",
    "tool",
    "subtask",
    "plan",
    "plan_step",
    "retrieval",
    "guardrail",
]
SpanStatus = Literal["ok", "error", "unfinished"]

# A contract rejection happens before the tool body runs; exec_error is
# a failure of the attempt itself and stays a tool span. The read-only
# guard also lands in exec_error — separating it would mean changing
# the tool contract shipped in ch04, so it is not claimed here.
GUARDRAIL_KINDS = frozenset({"unknown_tool", "invalid_args", "rejected", "timeout"})
# span() lets a host name its work. Only these two kinds are accepted;
# anything else folds back to subtask instead of widening the tree.
HOST_SPAN_KINDS = frozenset({"subtask", "retrieval"})
FailureLayer = Literal["tool", "budget", "handoff", "none"]
ViewKind = Literal["overview", "lineage", "budget"]

# A column name is a pattern, not a value: the SQL text is untrusted
# input to a view, and a name we forgot to list is a name that leaks.
# Over-masking a benign column costs one unreadable token; under-masking
# a salary column puts it in a file anyone can read.
SENSITIVE_PATTERNS: tuple[str, ...] = (
    r"\bhr_salary\b",
    r"\bsalary\b",
    r"\bphone\b",
    r"\bemail\b",
    r"\bid_card\b",
    r"\baccess_token\b",
    r"\bapi_key\b",
    r"\bsecret\b",
)
REDACTED = "[REDACTED]"


def redact(text: str | None, patterns: Sequence[str] = SENSITIVE_PATTERNS) -> str:
    """Mask sensitive column names in a VIEW, never in the log.

    The event log keeps the SQL verbatim because replay and audit need
    it. A trace is a projection with a different audience, so the
    masking belongs at the projection boundary.
    """
    if text is None:
        return ""
    out = text
    for pattern in patterns:
        out = re.sub(pattern, REDACTED, out, flags=re.IGNORECASE)
    return out


def result_hash(output: str) -> str:
    """Fingerprint a tool result as a MULTISET of rows.

    A SELECT without ORDER BY may return the same rows in a different
    order (ch05). Hashing the raw text would make one result look like
    two, so rows are sorted before the digest — the same multiset rule
    the judge has used since ch03. The row count stays in the digest so
    a truncated and a complete result cannot collide.
    """
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    head = lines[0] if lines else ""
    body = lines[1:]
    if head.endswith("row(s):"):
        rows = [line for line in body if not line.startswith("(... truncated")]
        canonical = f"{head}\n" + "\n".join(sorted(rows))
    else:
        # Error envelopes and schema text are not result sets; hash them
        # as one opaque string instead of pretending they have rows.
        canonical = output.strip()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def sql_hash(sql: str | None) -> str | None:
    if sql is None:
        return None
    return hashlib.sha256(sql.strip().encode("utf-8")).hexdigest()[:16]


def _milliseconds(start: str, end: str) -> float:
    """Duration comes from the timestamps already written on the events."""
    try:
        a = datetime.fromisoformat(start)
        b = datetime.fromisoformat(end)
    except (TypeError, ValueError):
        return 0.0
    try:
        return max(0.0, (b - a).total_seconds() * 1000.0)
    except TypeError:  # a naive and an aware stamp in one old log
        return 0.0


def _source_of(tool_name: str) -> str:
    """The qualified name carries provenance (ch14)."""
    if tool_name.startswith("mcp__"):
        parts = tool_name.split("__", 2)
        return parts[1] if len(parts) == 3 else "external"
    return "builtin"


@dataclass(frozen=True)
class Span:
    """One derived unit of work. Nothing here is persisted at runtime."""

    span_id: str
    parent_id: str | None
    name: str
    kind: SpanKind
    start_seq: int
    end_seq: int
    start_ts: str
    end_ts: str
    duration_ms: float
    status: SpanStatus
    attributes: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SpanTree:
    session_id: str
    question: str
    qid: str | None
    stopped: str
    final: str | None
    final_sql: str | None
    spans: tuple[Span, ...]

    def root(self) -> Span:
        return next(s for s in self.spans if s.kind == "session")

    def by_kind(self, kind: SpanKind) -> tuple[Span, ...]:
        return tuple(s for s in self.spans if s.kind == kind)

    def children(self, span_id: str) -> tuple[Span, ...]:
        return tuple(s for s in self.spans if s.parent_id == span_id)

    def path(self, span_id: str) -> tuple[Span, ...]:
        """Root -> ... -> span. The length of this path is the number of
        drill-downs a reader needs to reach the evidence."""
        by_id = {s.span_id: s for s in self.spans}
        chain: list[Span] = []
        current = by_id.get(span_id)
        while current is not None:
            chain.append(current)
            current = by_id.get(current.parent_id) if current.parent_id else None
        return tuple(reversed(chain))

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "question": self.question,
            "qid": self.qid,
            "stopped": self.stopped,
            "final": self.final,
            "final_sql": self.final_sql,
            "spans": [s.to_dict() for s in self.spans],
        }


@dataclass
class _Open:
    """A boundary seen but not yet paired. Mutable, short-lived, and
    never written down — the log has no 'in-flight span' concept."""

    span_id: str
    parent_id: str | None
    name: str
    kind: SpanKind
    start_seq: int
    start_ts: str
    attributes: dict
    status: SpanStatus = "ok"

    def close(self, end: Event, status: SpanStatus | None = None) -> Span:
        return Span(
            self.span_id,
            self.parent_id,
            self.name,
            self.kind,
            self.start_seq,
            end.seq,
            self.start_ts,
            end.ts,
            _milliseconds(self.start_ts, end.ts),
            status or self.status,
            dict(self.attributes),
        )


def read_log(path: Path) -> list[Event]:
    """The offline entry: JSONL bytes -> events. Nothing else is read."""
    return [
        Event.from_dict(json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@contextmanager
def span(
    session: Session,
    name: str,
    *,
    kind: SpanKind = "subtask",
    parent_id: str | None = None,
    attributes: dict | None = None,
) -> Iterator[str]:
    """Bracket host work with two events in the same append-only log.

    The id is derived from the sequence number the next append will get,
    so two replays of one script produce identical ids. No clock, no
    duration, no separate trace file: the derivation below still does
    all the measuring.
    """
    span_id = f"sp-{len(session.events) + 1}"
    session.append(
        "span_started",
        {
            "span_id": span_id,
            "name": name,
            "kind": kind,
            "parent_id": parent_id,
            "attributes": dict(attributes or {}),
        },
    )
    try:
        yield span_id
    except BaseException as exc:
        session.append(
            "span_finished",
            {
                "span_id": span_id,
                "status": "error",
                "error": type(exc).__name__,
            },
        )
        raise
    else:
        session.append("span_finished", {"span_id": span_id, "status": "ok"})


def _mask_value(value: object, redaction: EnforcedRedaction) -> object:
    """Walk a span attribute and mask every string it contains.

    A warning list or a nested payload is not a scalar: masking only the
    top level would leave a sensitive column name one bracket deeper in
    the very view that was supposed to be safe.
    """
    if isinstance(value, str):
        return redaction.trace(value).text
    if isinstance(value, dict):
        return {k: _mask_value(v, redaction) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_mask_value(v, redaction) for v in value)
    return value


def derive_spans(
    events: Iterable[Event],
    *,
    session_id: str = "",
    redaction: EnforcedRedaction | None = None,
) -> SpanTree:
    """Fold a session log into a span tree. Pure function of the facts.

    Pairing is by explicit id (tool call id, span id), never by "the
    most recent open span": a parallel dispatch can interleave calls and
    results, and an implicit stack would attach a result to its
    neighbour. Steps are delimited by budget_updated, which the loop
    writes once per model turn before any content event.

    A redaction assembly, when supplied, masks the projection before it
    is returned — the trace exit shares its rule set with the answer and
    audit exits. The event log underneath is never rewritten, so replay
    and investigation still see the verbatim text.
    """
    log = list(events)
    spans: list[Span] = []
    root: _Open | None = None
    step: _Open | None = None
    chat: _Open | None = None
    tools: dict[str, _Open] = {}
    subtasks: dict[str, _Open] = {}
    plan_span: _Open | None = None
    plan_steps: dict[str, _Open] = {}
    replans: list[dict] = []
    warnings: list[dict] = []
    exceeded: list[dict] = []
    question = ""
    qid: str | None = None
    final: str | None = None
    stopped = "running"
    prev: Event | None = None
    turn = 0
    root_id = "sp-session"

    def close_chat(end: Event) -> None:
        nonlocal chat
        if chat is not None:
            spans.append(chat.close(end))
            chat = None

    def close_step(end: Event) -> None:
        nonlocal step
        close_chat(end)
        if step is not None:
            spans.append(step.close(end))
            step = None

    def guard_point(event: Event, action: str, payload: dict) -> Span:
        """A budget decision is a point, not an interval: the event is
        both boundaries, so the derived duration is zero. Its parent is
        the turn that was running when the decision was written."""
        return _Open(
            f"sp-guard-{event.seq}",
            step.span_id if step is not None else root_id,
            f"guardrail {action}",
            "guardrail",
            event.seq,
            event.ts,
            {
                "gen_ai.operation.name": "guardrail",
                "guardrail.layer": "budget",
                "guardrail.action": action,
                "guardrail.dimension": payload.get("dimension"),
            },
        ).close(event)

    for event in log:
        kind = event.kind
        payload = event.payload
        if kind == "session_started":
            question = str(payload.get("question", ""))
            qid = payload.get("qid")
            root = _Open(
                root_id,
                None,
                "gen_ai.session",
                "session",
                event.seq,
                event.ts,
                {
                    "gen_ai.operation.name": "session",
                    # Masking belongs to the view: a derivation that
                    # baked in one redaction policy would have to be
                    # recomputed whenever the policy changed.
                    "question": question,
                    "qid": qid,
                    "budget": payload.get("budget"),
                },
            )
        elif kind == "budget_updated":
            if prev is not None:
                close_step(prev)
            turn += 1
            step_id = f"sp-step-{turn}"
            step = _Open(
                step_id,
                root_id,
                f"turn.{turn}",
                "step",
                event.seq,
                event.ts,
                {
                    "turn": turn,
                    "gen_ai.usage.input_tokens": payload.get("input_tokens", 0),
                    "gen_ai.usage.output_tokens": payload.get("output_tokens", 0),
                    "tokens_total": payload.get("tokens_total"),
                    "tool_calls": payload.get("tool_calls"),
                },
            )
            chat = _Open(
                f"sp-chat-{turn}",
                step_id,
                "gen_ai.chat",
                "chat",
                event.seq,
                event.ts,
                {
                    "gen_ai.operation.name": "chat",
                    "gen_ai.usage.input_tokens": payload.get("input_tokens", 0),
                    "gen_ai.usage.output_tokens": payload.get("output_tokens", 0),
                },
            )
        elif kind == "tool_called":
            if prev is not None:
                close_chat(prev)
            call_id = str(payload.get("id", ""))
            tool_name = str(payload.get("name", ""))
            args = payload.get("args") or {}
            sql = args.get("sql") if isinstance(args, dict) else None
            tools[call_id] = _Open(
                f"sp-tool-{event.seq}",
                step.span_id if step is not None else root_id,
                f"execute_tool {tool_name}",
                "tool",
                event.seq,
                event.ts,
                {
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.tool.name": tool_name,
                    "source": _source_of(tool_name),
                    "gen_ai.tool.arguments": dict(args)
                    if isinstance(args, dict)
                    else {},
                    "gen_ai.tool.sql": sql if isinstance(sql, str) else None,
                },
            )
        elif kind == "tool_result":
            call_id = str(payload.get("id", ""))
            opened = tools.pop(call_id, None)
            if opened is None:
                # An orphan result is a fact about the log, not a reason
                # to invent a call for it.
                continue
            output = str(payload.get("output", ""))
            error = payload.get("error")
            error_kind = error.get("kind") if isinstance(error, dict) else None
            if error_kind in GUARDRAIL_KINDS:
                # The same result is also a guardrail fact: the call was
                # turned away before the tool body ran. One event, two
                # projections — no second copy of the result is written.
                spans.append(
                    _Open(
                        f"sp-guard-{event.seq}",
                        opened.parent_id,
                        f"guardrail {error_kind}",
                        "guardrail",
                        event.seq,
                        event.ts,
                        {
                            "gen_ai.operation.name": "guardrail",
                            "guardrail.layer": "contract",
                            "guardrail.action": "reject",
                            "guardrail.kind": error_kind,
                            "gen_ai.tool.name": opened.attributes.get(
                                "gen_ai.tool.name"
                            ),
                        },
                    ).close(event)
                )
            ok = bool(payload.get("ok", False))
            opened.attributes.update(
                {
                    "ok": ok,
                    "error.type": error_kind,
                    "result_hash": result_hash(output),
                    "output_chars": len(output),
                    "rows": _row_count(output),
                }
            )
            spans.append(opened.close(event, "ok" if ok else "error"))
        elif kind == "span_started":
            sub_id = str(payload.get("span_id", ""))
            # span() has always written a kind; the reader used to ignore
            # it and call every host span a subtask. Honour the declared
            # kind so retrieval work is not flattened into "subtask".
            written_kind = payload.get("kind", "subtask")
            host_kind = written_kind if written_kind in HOST_SPAN_KINDS else "subtask"
            subtasks[sub_id] = _Open(
                sub_id,
                payload.get("parent_id")
                or (step.span_id if step is not None else root_id),
                str(payload.get("name", "subtask")),
                host_kind,
                event.seq,
                event.ts,
                dict(payload.get("attributes") or {}),
            )
        elif kind == "span_finished":
            sub_id = str(payload.get("span_id", ""))
            opened = subtasks.pop(sub_id, None)
            if opened is not None:
                opened.attributes["result"] = payload.get("status", "ok")
                if payload.get("error"):
                    opened.attributes["error.type"] = payload["error"]
                spans.append(
                    opened.close(
                        event,
                        "error" if payload.get("status") == "error" else "ok",
                    )
                )
        elif kind == "plan_created":
            plan = payload.get("plan") or {}
            declared = plan.get("steps") if isinstance(plan, dict) else None
            plan_span = _Open(
                "sp-plan",
                root_id,
                "gen_ai.plan",
                "plan",
                event.seq,
                event.ts,
                {
                    "gen_ai.operation.name": "plan",
                    "steps": len(declared) if isinstance(declared, list) else 0,
                    "version": plan.get("version") if isinstance(plan, dict) else None,
                    # Same list object: replanned events land here without
                    # the derivation having to keep a separate record.
                    "replans": replans,
                },
            )
        elif kind == "step_started":
            plan_step_id = str(payload.get("step_id", ""))
            if plan_step_id in plan_steps and prev is not None:
                # A step re-run before its predecessor closed means the
                # earlier conclusion never came back to the orchestrator.
                spans.append(plan_steps.pop(plan_step_id).close(prev, "unfinished"))
            plan_steps[plan_step_id] = _Open(
                f"sp-plan-step-{event.seq}",
                plan_span.span_id if plan_span is not None else root_id,
                f"gen_ai.plan.step {plan_step_id}",
                "plan_step",
                event.seq,
                event.ts,
                {
                    "step_id": plan_step_id,
                    "goal": payload.get("goal"),
                    # The explicit link to the step's own session log.
                    "session": payload.get("session"),
                },
            )
        elif kind == "step_done":
            plan_step_id = str(payload.get("step_id", ""))
            opened_step = plan_steps.pop(plan_step_id, None)
            if opened_step is not None:
                opened_step.attributes.update(
                    {
                        "ok": payload.get("ok"),
                        "stopped": payload.get("stopped"),
                        "session": payload.get("session"),
                        "tokens": payload.get("tokens"),
                        "answer_chars": len(str(payload.get("answer") or "")),
                    }
                )
                spans.append(
                    opened_step.close(event, "ok" if payload.get("ok") else "error")
                )
        elif kind == "replanned":
            replans.append(dict(payload))
        elif kind == "budget_warning":
            warnings.append(dict(payload))
            spans.append(guard_point(event, "warn", payload))
        elif kind == "budget_exceeded":
            exceeded.append(dict(payload))
            spans.append(guard_point(event, "stop", payload))
        elif kind == "dry_plan_failed":
            # A pre-execution refusal is a point, not an interval: the
            # rule that stopped the statement is the whole attribution,
            # and its parent is the turn that was running.
            spans.append(
                _Open(
                    f"sp-guard-{event.seq}",
                    step.span_id if step is not None else root_id,
                    "guardrail dry_plan",
                    "guardrail",
                    event.seq,
                    event.ts,
                    {
                        "gen_ai.operation.name": "guardrail",
                        "guardrail.layer": "dry_plan",
                        "guardrail.action": "stop",
                        "guardrail.dimension": payload.get("check"),
                        "guardrail.kind": payload.get("kind"),
                        "guardrail.rule": payload.get("rule"),
                    },
                ).close(event)
            )
        elif kind in (
            "repair_attempt",
            "lesson_recalled",
            "lesson_learned",
            "repair_escalated",
        ):
            # A repair decision is a point, not an interval: the class,
            # the action and the attempt number are the whole attribution.
            # Deriving it from the same log the loop wrote is what makes a
            # trace able to answer "what did round 2 change?" later.
            action = str(payload.get("action") or kind)
            spans.append(
                _Open(
                    f"sp-guard-{event.seq}",
                    step.span_id if step is not None else root_id,
                    f"guardrail repair {action}",
                    "guardrail",
                    event.seq,
                    event.ts,
                    {
                        "gen_ai.operation.name": "guardrail",
                        "guardrail.layer": "repair",
                        "guardrail.action": action,
                        "guardrail.event": kind,
                        "guardrail.attempt": payload.get("attempt"),
                        "guardrail.error_class": payload.get("error_class"),
                        "guardrail.source": payload.get("source"),
                        "guardrail.rule": payload.get("rule"),
                        "guardrail.count": payload.get("count"),
                    },
                ).close(event)
            )
        elif kind in ("subject_bound", "policy_denied"):
            # A policy decision is a point, not an interval: the
            # subject and the rule are the whole attribution. Both are
            # derived from the same event log the loop wrote, so a
            # refusal can be audited without re-running the query.
            action = "deny" if kind == "policy_denied" else "bind_subject"
            denials = payload.get("denials") or []
            spans.append(
                _Open(
                    f"sp-guard-{event.seq}",
                    step.span_id if step is not None else root_id,
                    f"guardrail policy {action}",
                    "guardrail",
                    event.seq,
                    event.ts,
                    {
                        "gen_ai.operation.name": "guardrail",
                        "guardrail.layer": "policy",
                        "guardrail.action": action,
                        "guardrail.event": kind,
                        "guardrail.subject": payload.get("subject")
                        or payload.get("name"),
                        "guardrail.rule": (denials[0].get("name") if denials else None),
                        "guardrail.kind": (denials[0].get("kind") if denials else None),
                    },
                ).close(event)
            )
        elif kind in ("semantic_sql_bound", "semantic_sql_rejected"):
            # The SQL lane's two decisions are points, not intervals: a
            # bound statement records its resolved plan signature, a
            # refusal records which gate stopped it. Both come from the
            # same append-only log the intent lane writes, so a reader can
            # ask which catalog a complex query was bound against without
            # replaying it.
            action = "bind" if kind == "semantic_sql_bound" else "reject"
            spans.append(
                _Open(
                    f"sp-guard-{event.seq}",
                    step.span_id if step is not None else root_id,
                    f"guardrail semantic_sql {action}",
                    "guardrail",
                    event.seq,
                    event.ts,
                    {
                        "gen_ai.operation.name": "guardrail",
                        "guardrail.layer": "semantic_sql",
                        "guardrail.action": action,
                        "guardrail.event": kind,
                        "guardrail.kind": payload.get("kind"),
                        "guardrail.subject": payload.get("subject"),
                        "guardrail.plan_signature": payload.get("plan_signature"),
                        "guardrail.views": len(payload.get("views") or []),
                    },
                ).close(event)
            )
        elif kind in (
            "recovery_started",
            "recovery_action",
            "recovery_settled",
            "recovery_escalated",
            "checkpoint_taken",
            "degraded",
        ):
            # Recovery happens outside the loop, but its decisions are
            # in the same log. Folding them as points keeps the rung,
            # its cost and the degradation label visible to a reader
            # without adding an interval that never had a start event.
            action = {
                "recovery_started": "start",
                "recovery_action": str(payload.get("action") or "act"),
                "recovery_settled": (
                    "settle" if payload.get("recovered") else "exhausted"
                ),
                "recovery_escalated": "escalate",
                "checkpoint_taken": "checkpoint",
                "degraded": "degrade",
            }[kind]
            spans.append(
                _Open(
                    f"sp-guard-{event.seq}",
                    step.span_id if step is not None else root_id,
                    f"guardrail recovery {action}",
                    "guardrail",
                    event.seq,
                    event.ts,
                    {
                        "gen_ai.operation.name": "guardrail",
                        "guardrail.layer": "recovery",
                        "guardrail.action": action,
                        "guardrail.event": kind,
                        "guardrail.level": payload.get("level"),
                        "guardrail.failure_class": payload.get("failure_class"),
                        "guardrail.cost": payload.get("cost"),
                        "guardrail.attempt": payload.get("attempt"),
                        "guardrail.label": payload.get("label"),
                        "guardrail.digest": payload.get("digest"),
                    },
                ).close(event)
            )
        elif kind in (
            "principal_bound",
            "approval_requested",
            "approval_granted",
            "approval_denied",
            "approval_expired",
            "refusal_recorded",
            "redaction_applied",
        ):
            # Governance decisions are points, not intervals: the same
            # event is both boundaries. Keeping them in the derived tree
            # is what lets a reader ask "who approved this, and when"
            # without opening a second, separately maintained log.
            action = {
                "principal_bound": "bind",
                "approval_requested": "request",
                "approval_granted": "grant",
                "approval_denied": "deny",
                "approval_expired": "expire",
                "refusal_recorded": "refuse",
                "redaction_applied": "mask",
            }[kind]
            spans.append(
                _Open(
                    f"sp-guard-{event.seq}",
                    step.span_id if step is not None else root_id,
                    f"guardrail governance {action}",
                    "guardrail",
                    event.seq,
                    event.ts,
                    {
                        "gen_ai.operation.name": "guardrail",
                        "guardrail.layer": "governance",
                        "guardrail.action": action,
                        "guardrail.event": kind,
                        "guardrail.rule": payload.get("rule"),
                        "guardrail.ticket_id": payload.get("ticket_id"),
                        "guardrail.actor": payload.get("actor"),
                        "guardrail.kind": payload.get("kind"),
                        "guardrail.exit": payload.get("exit"),
                        "guardrail.hits": payload.get("hits"),
                    },
                ).close(event)
            )
        elif kind in (
            "clarification_requested",
            "clarification_resolved",
            "grounding_checked",
            "grounding_failed",
            "grounding_skipped",
        ):
            # Both guardrails are decisions made at an interaction
            # boundary, not intervals of work. Deriving them from the
            # same event log lets a reader ask "which caliber was
            # assumed, and which answer number had no source" months
            # later without replaying a query. grounding_skipped is the
            # boundary saying the discipline had no premise this turn —
            # a fact a trace owes its reader, not the absence of one.
            layer = "clarification" if kind.startswith("clarification") else "grounding"
            action = {
                "clarification_requested": "ask",
                "clarification_resolved": "resolve",
                "grounding_checked": "check",
                "grounding_failed": "restatement",
                "grounding_skipped": "skip",
            }[kind]
            spans.append(
                _Open(
                    f"sp-guard-{event.seq}",
                    step.span_id if step is not None else root_id,
                    f"guardrail {layer} {action}",
                    "guardrail",
                    event.seq,
                    event.ts,
                    {
                        "gen_ai.operation.name": "guardrail",
                        "guardrail.layer": layer,
                        "guardrail.action": action,
                        "guardrail.event": kind,
                        "guardrail.kind": payload.get("kind")
                        or payload.get("request_kind"),
                        "guardrail.term": payload.get("term"),
                        "guardrail.assumed": payload.get("assumed"),
                        "guardrail.source": payload.get("source"),
                        "guardrail.used": len(payload.get("used") or []),
                        "guardrail.unsourced": len(payload.get("unsourced") or []),
                    },
                ).close(event)
            )
        elif kind == "session_finished":
            stopped = str(payload.get("stopped", "running"))
            final = payload.get("final")
        prev = event

    end = prev or (log[0] if log else None)
    if end is not None:
        close_step(end)
        for opened in tools.values():
            # A call with no result is the log's shape for a handoff that
            # never came back (ch05's dangling call, ch13's lost packet).
            spans.append(opened.close(end, "unfinished"))
        for opened in subtasks.values():
            spans.append(opened.close(end, "unfinished"))
        for opened in plan_steps.values():
            # A step with no step_done is the plan-shaped handoff: the
            # orchestrator never received its conclusion.
            spans.append(opened.close(end, "unfinished"))
        if plan_span is not None:
            plan_span.attributes["replans"] = replans
            spans.append(plan_span.close(end))
        if root is not None:
            root.attributes.update(
                {
                    "stop_reason": stopped,
                    "warnings": warnings,
                    "exceeded": exceeded,
                    "span_count": len(spans) + 1,
                }
            )
            root_status: SpanStatus = "ok" if stopped == "answered" else "error"
            spans.append(root.close(end, root_status))

    if root is None:
        # A log without its first fact is torn or edited. Inventing a
        # root span would make the trace look complete when it is not.
        raise ValueError("log has no session_started event; trace cannot be derived")

    spans.sort(key=lambda s: (s.start_seq, s.span_id))
    final_sql = extract_sql(final or "")
    if redaction is not None:
        spans = [
            replace(
                item,
                attributes={
                    key: _mask_value(value, redaction)
                    for key, value in item.attributes.items()
                },
            )
            for item in spans
        ]
        question = redaction.trace(question).text
        qid = redaction.trace(qid).text if qid else qid
        final = redaction.trace(final).text if final is not None else None
        final_sql = redaction.trace(final_sql).text if final_sql is not None else None
    return SpanTree(
        session_id,
        question,
        qid,
        stopped,
        final,
        final_sql,
        tuple(spans),
    )


def _row_count(output: str) -> int | None:
    head = output.splitlines()[0] if output.splitlines() else ""
    if not head.endswith("row(s):"):
        return None
    try:
        return int(head.split()[0])
    except (ValueError, IndexError):
        return None


@dataclass(frozen=True)
class LineageStep:
    seq: int
    span_id: str
    tool: str
    source: str
    sql: str | None
    ok: bool
    error_kind: str | None
    result_hash: str
    rows: int | None


@dataclass(frozen=True)
class Lineage:
    """question -> tool calls -> SQL -> result fingerprint -> final SQL.

    The chain stops at the final SQL's own fingerprint. The log does
    not contain the final answer's result set: that is computed fresh
    by the judge, and a projection cannot replay the world (ch05).
    """

    question: str
    qid: str | None
    steps: tuple[LineageStep, ...]
    final_sql: str | None
    final_sql_hash: str | None
    final: str | None

    def to_dict(self) -> dict:
        return asdict(self)


def query_lineage(tree: SpanTree) -> Lineage:
    """Lineage is a projection of the tool spans, not a second record."""
    steps: list[LineageStep] = []
    for s in tree.by_kind("tool"):
        a = s.attributes
        sql = a.get("gen_ai.tool.sql")
        steps.append(
            LineageStep(
                s.start_seq,
                s.span_id,
                str(a.get("gen_ai.tool.name", "")),
                str(a.get("source", "unknown")),
                sql if isinstance(sql, str) else None,
                bool(a.get("ok", False)),
                a.get("error.type"),
                str(a.get("result_hash", "")),
                a.get("rows"),
            )
        )
    steps.sort(key=lambda x: x.seq)
    return Lineage(
        tree.question,
        tree.qid,
        tuple(steps),
        tree.final_sql,
        sql_hash(tree.final_sql),
        tree.final,
    )


@dataclass(frozen=True)
class FamilyStep:
    """One plan step and the session log it explicitly names."""

    step_id: str
    session_id: str
    tree: SpanTree | None
    missing: bool


@dataclass(frozen=True)
class SessionFamily:
    """A plan walk is a family of logs, not one tree.

    The orchestrator log holds the plan's shape; each step owns a
    separate session log. derive_spans stays a projection of one log;
    the family joins those projections by the `session` field the loop
    already writes in step_started / step_done.
    """

    root: SpanTree
    steps: tuple[FamilyStep, ...]
    missing: tuple[str, ...]

    def path_to(self, session_id: str) -> tuple[str, ...]:
        """Root -> plan step -> step session. Four nodes at most, so a
        plan-shaped failure still locates within three drill-downs."""
        for step in self.steps:
            if step.session_id == session_id:
                return (
                    self.root.root().name,
                    "gen_ai.plan",
                    f"gen_ai.plan.step {step.step_id}",
                    session_id,
                )
        return ()


def derive_family(store: SessionStore, root_session_id: str) -> SessionFamily:
    """Fold a plan walk: the orchestrator tree plus every step tree.

    The association is an explicit session id in the events, not a
    naming convention or a directory scan. A missing step log is a
    fact about the family — it is reported, never invented, and a
    reader can still see that the step ran.
    """
    root = derive_spans(
        read_log(store.path(root_session_id)), session_id=root_session_id
    )
    steps: list[FamilyStep] = []
    missing: list[str] = []
    for plan_span in root.by_kind("plan_step"):
        step_id = str(plan_span.attributes.get("step_id", ""))
        sid = plan_span.attributes.get("session")
        if not isinstance(sid, str) or not sid:
            continue
        path = store.path(sid)
        if not path.exists():
            missing.append(sid)
            steps.append(FamilyStep(step_id, sid, None, True))
            continue
        tree = derive_spans(read_log(path), session_id=sid)
        steps.append(FamilyStep(step_id, sid, tree, False))
    return SessionFamily(root, tuple(steps), tuple(missing))


def render_family(family: SessionFamily) -> str:
    """The view a plan walk needs: one row per step session."""
    plans = family.root.by_kind("plan")
    replans = len(plans[0].attributes.get("replans", [])) if plans else 0
    lines = [
        f"family {family.root.session_id} stopped={family.root.stopped}"
        f" plan_steps={len(family.root.by_kind('plan_step'))}"
        f" replans={replans} missing={len(family.missing)}"
    ]
    for step in family.steps:
        if step.tree is None:
            lines.append(
                f"  {step.step_id:<6} session={step.session_id}"
                " MISSING (log not on disk)"
            )
            continue
        tree = step.tree
        tokens = sum(
            s.attributes.get("gen_ai.usage.input_tokens", 0)
            + s.attributes.get("gen_ai.usage.output_tokens", 0)
            for s in tree.by_kind("step")
        )
        lines.append(
            f"  {step.step_id:<6} session={step.session_id}"
            f" stopped={tree.stopped:<12} spans={len(tree.spans):<3}"
            f" tools={len(tree.by_kind('tool')):<2} tokens={tokens}"
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class Diagnosis:
    layer: FailureLayer
    evidence: str
    span_id: str | None
    path: tuple[str, ...]
    drills: int


@dataclass(frozen=True)
class ContextBlock:
    """One block as it actually reached the model, sliced back out of
    the system message. The log holds that text once; this is a view of
    it, not a second copy written at runtime."""

    source: str
    text: str
    position: str
    score: float
    tokens: int
    declared_hash: str
    observed_hash: str

    @property
    def matched(self) -> bool:
        return self.declared_hash == self.observed_hash


@dataclass(frozen=True)
class ContextAudit:
    """The retrieval decision, folded from the log. `matched` counts the
    declared blocks whose text in the system message hashes to the
    declared fingerprint; `total` is how many blocks were declared."""

    question: str
    retriever: str
    tokenizer: str
    token_budget: int
    tokens: int
    text_chars: int
    text_hash: str
    score_floor: float
    sources: tuple[str, ...]
    entries: tuple[dict, ...]
    blocks: tuple[ContextBlock, ...]
    matched_sources: tuple[str, ...]
    matched: int
    total: int

    @property
    def complete(self) -> bool:
        return self.total > 0 and self.matched == self.total


def _declared_blocks(system_text: str, sources: Sequence[str]) -> dict[str, str]:
    """Split the brief-shaped tail of a system prompt back into blocks.

    A brief renders as "[source]\\ntext" blocks joined by a blank line.
    Only declared sources are cut, so instructions and tool descriptions
    earlier in the prompt cannot be mistaken for retrieved context.
    """
    marks = sorted(
        (system_text.find(f"[{source}]\n"), source)
        for source in sources
        if f"[{source}]\n" in system_text
    )
    blocks: dict[str, str] = {}
    for i, (start, source) in enumerate(marks):
        begin = start + len(f"[{source}]\n")
        finish = marks[i + 1][0] if i + 1 < len(marks) else len(system_text)
        blocks[source] = system_text[begin:finish].strip()
    return blocks


def context_audit(events: Iterable[Event]) -> ContextAudit | None:
    """Check the declared selection against what the model received.

    The retrieval span records the shape of the selection; the system
    message records its words. Both are facts in the same log. Matching
    each block's fingerprint catches a block that was dropped, swapped,
    or edited on the way into the prompt. It does not judge whether a
    definition inside a block is correct — that is the glossary's and
    the evaluation's job, not an observability check.
    """
    log = list(events)
    started = next(
        (
            e
            for e in log
            if e.kind == "span_started" and e.payload.get("kind") == "retrieval"
        ),
        None,
    )
    if started is None:
        return None
    attrs = dict(started.payload.get("attributes") or {})
    system_text = ""
    question = ""
    for event in log:
        if event.kind == "session_started":
            question = str(event.payload.get("question", ""))
        elif event.kind == "message_added" and event.payload.get("kind") == "system":
            system_text = str(event.payload.get("text", ""))
            break
    entries = tuple(dict(e) for e in attrs.get("entries", []))
    sources = tuple(str(s) for s in attrs.get("sources", []))
    declared = _declared_blocks(system_text, sources)
    items: list[ContextBlock] = []
    for entry in entries:
        source = str(entry.get("source"))
        observed = declared.get(source, "")
        items.append(
            ContextBlock(
                source=source,
                text=observed,
                position=str(entry.get("position", "?")),
                score=float(entry.get("score", 0)),
                tokens=int(entry.get("tokens", 0)),
                declared_hash=str(entry.get("hash") or ""),
                observed_hash=hashlib.sha256(
                    observed.strip().encode("utf-8")
                ).hexdigest()[:16],
            )
        )
    blocks = tuple(items)
    matched_sources = tuple(b.source for b in blocks if b.matched)
    return ContextAudit(
        question=question,
        retriever=str(attrs.get("retriever", "?")),
        tokenizer=str(attrs.get("tokenizer", "?")),
        token_budget=int(attrs.get("token_budget", 0)),
        tokens=int(attrs.get("tokens", 0)),
        text_chars=int(attrs.get("text_chars", 0)),
        text_hash=str(attrs.get("text_hash", "")),
        score_floor=float(attrs.get("score_floor", 0.0)),
        sources=sources,
        entries=entries,
        blocks=blocks,
        matched_sources=matched_sources,
        matched=len(matched_sources),
        total=len(entries),
    )


def render_context(
    audit: ContextAudit | None,
    *,
    patterns: Sequence[str] = SENSITIVE_PATTERNS,
) -> str:
    """The retrieval checklist as text. Masking stays in the view."""
    if audit is None:
        return "no retrieval span in this log (no context builder attached)"
    lines = [
        f"retriever={audit.retriever} tokenizer={audit.tokenizer}"
        f" floor={audit.score_floor:g} budget={audit.token_budget}",
        f"tokens={audit.tokens} text_chars={audit.text_chars}"
        f" text_hash={audit.text_hash}",
        f"blocks={audit.total} matched={audit.matched} complete={audit.complete}",
    ]
    for entry in audit.entries:
        source = str(entry.get("source"))
        verified = "ok" if source in audit.matched_sources else "MISS"
        lines.append(
            f"  {redact(source, patterns):<34}"
            f" {str(entry.get('position')):<8}"
            f" score={float(entry.get('score', 0)):8.4f}"
            f" tokens={int(entry.get('tokens', 0)):5}"
            f" hash={entry.get('hash')} {verified}"
        )
    return "\n".join(lines)


MAX_CONTEXT_CHARS = 2000


def render_context_blocks(
    audit: ContextAudit | None,
    *,
    patterns: Sequence[str] = SENSITIVE_PATTERNS,
    limit: int = MAX_CONTEXT_CHARS,
    raw: bool = False,
) -> str:
    """The retrieved text itself, sliced back out of the system message.

    Nothing here is a second copy in the log: the log holds the prompt
    once, and this view cuts it by the declared [source] headers. A block
    edited on its way into the prompt shows the ACTUAL text it now
    carries, with matched=False — which is the point of showing text at
    all, rather than only a fingerprint.
    """
    if audit is None:
        return "no retrieval span in this log"
    active = () if raw else patterns
    lines: list[str] = []
    for block in audit.blocks:
        text = block.text if raw else redact(block.text, active)
        if not raw and len(text) > limit:
            text = text[:limit] + f"\n... [truncated {len(text) - limit} chars]"
        lines.append(
            f"[{redact(block.source, active)}] position={block.position}"
            f" hash={block.observed_hash} matched={block.matched}"
        )
        lines.append(text)
    return "\n".join(lines)


def render_guardrails(tree: SpanTree) -> str:
    """The interception layer, folded from events that were already
    there: budget decisions and contract rejections before a tool body."""
    spans = tree.by_kind("guardrail")
    lines = [f"session {tree.session_id}  guardrails={len(spans)}"]
    for s in spans:
        a = s.attributes
        lines.append(
            f"  #{s.start_seq:<3} layer={a.get('guardrail.layer')}"
            f" action={a.get('guardrail.action')}"
            f" kind={a.get('guardrail.kind') or a.get('guardrail.dimension') or '-'}"
        )
    return "\n".join(lines)


def diagnose(tree: SpanTree) -> Diagnosis:
    """Layered attribution: each drill eliminates one layer.

    Budget first (a designed stop writes an explicit event), then an
    unfinished call or an unfinished plan step (the handoff never
    returned), then a failed tool result. A run that answers cleanly
    has no layer to attribute.
    """
    root = tree.root()
    steps = tree.by_kind("step")
    last_step = steps[-1].span_id if steps else root.span_id
    budget = root.attributes.get("exceeded") or []
    if budget or tree.stopped == "budget_exceeded":
        dim = budget[0].get("dimension", "?") if budget else "?"
        return Diagnosis(
            "budget",
            f"budget_exceeded dimension={dim} stop_reason={tree.stopped}",
            last_step,
            (root.name, f"turn.{len(steps)}"),
            1,
        )
    unfinished = [s for s in tree.by_kind("tool") if s.status == "unfinished"]
    if unfinished:
        target = unfinished[-1]
        return Diagnosis(
            "handoff",
            f"tool_called {target.attributes.get('gen_ai.tool.name')} "
            "has no tool_result",
            target.span_id,
            tuple(s.name for s in tree.path(target.span_id)),
            len(tree.path(target.span_id)) - 1,
        )
    plan_bad = [
        s for s in tree.by_kind("plan_step") if s.status in ("unfinished", "error")
    ]
    if plan_bad or tree.stopped == "plan_failed":
        target = plan_bad[-1] if plan_bad else None
        path = tree.path(target.span_id) if target is not None else (root,)
        detail = (
            f"plan step {target.attributes.get('step_id', '?')} "
            f"status={target.status} session={target.attributes.get('session')}"
            if target is not None
            else f"stop_reason={tree.stopped}, no failed step span"
        )
        return Diagnosis(
            "handoff",
            detail,
            target.span_id if target is not None else None,
            tuple(s.name for s in path),
            len(path) - 1,
        )
    failed = [s for s in tree.by_kind("tool") if s.status == "error"]
    if failed:
        target = failed[-1]
        return Diagnosis(
            "tool",
            f"{target.attributes.get('gen_ai.tool.name')} "
            f"error.type={target.attributes.get('error.type')}",
            target.span_id,
            tuple(s.name for s in tree.path(target.span_id)),
            len(tree.path(target.span_id)) - 1,
        )
    return Diagnosis(
        "none", f"no failure event; stop_reason={tree.stopped}", None, (root.name,), 0
    )


def render_terminal(
    tree: SpanTree,
    *,
    kind: ViewKind = "overview",
    patterns: Sequence[str] = SENSITIVE_PATTERNS,
) -> str:
    """Three views over one tree. The return value is a string so a
    test can compare two renders byte for byte."""
    if kind == "lineage":
        return _render_lineage(tree, patterns)
    if kind == "budget":
        return _render_budget(tree)
    return _render_overview(tree, patterns)


def _render_overview(tree: SpanTree, patterns: Sequence[str]) -> str:
    lines = [
        f"session {tree.session_id}  qid={tree.qid}  stopped={tree.stopped}",
        f"question: {redact(tree.question, patterns)}",
        f"spans={len(tree.spans)}  question_chars={len(tree.question)}",
    ]
    by_parent: dict[str | None, list[Span]] = {}
    for s in tree.spans:
        by_parent.setdefault(s.parent_id, []).append(s)

    def walk(parent: str | None, depth: int) -> None:
        for s in sorted(by_parent.get(parent, []), key=lambda x: x.start_seq):
            label = redact(s.name, patterns)
            attrs = ""
            if s.kind == "tool":
                attrs = (
                    f" ok={s.attributes.get('ok')}"
                    f" hash={s.attributes.get('result_hash')}"
                )
                if s.attributes.get("error.type"):
                    attrs += f" error={s.attributes['error.type']}"
            elif s.kind == "guardrail":
                attrs = (
                    f" guard={s.attributes.get('guardrail.action')}"
                    f"/{s.attributes.get('guardrail.layer')}"
                )
            lines.append(
                f"{'  ' * depth}|- {label:<38} {s.status:<10}"
                f" {s.duration_ms:8.0f}ms{attrs}"
            )
            walk(s.span_id, depth + 1)

    walk(None, 1)
    return "\n".join(lines)


def _render_lineage(tree: SpanTree, patterns: Sequence[str]) -> str:
    lineage = query_lineage(tree)
    lines = [
        f"question  {redact(lineage.question, patterns)}",
        f"qid       {lineage.qid}",
    ]
    for step in lineage.steps:
        sql = redact(step.sql, patterns).replace("\n", " ")
        if len(sql) > 88:
            # A silent truncation would turn an audited statement into a
            # different one without saying so.
            sql = sql[:85] + "..."
        suffix = f" [{sql}]" if sql else ""
        lines.append(
            f"  #{step.seq:<3} {step.tool}({step.source}){suffix}\n"
            f"        ok={step.ok} rows={step.rows}"
            f" error={step.error_kind}"
            f" result_hash={step.result_hash}"
        )
    lines.append(
        f"answer_sql_hash={lineage.final_sql_hash}"
        f"  (log has no final result set; the judge computes it)"
    )
    return "\n".join(lines)


def _render_budget(tree: SpanTree) -> str:
    lines = [f"session {tree.session_id}  stopped={tree.stopped}"]
    total_in = total_out = 0
    for s in tree.by_kind("step"):
        a = s.attributes
        i, o = (
            a.get("gen_ai.usage.input_tokens", 0),
            a.get("gen_ai.usage.output_tokens", 0),
        )
        total_in += i
        total_out += o
        tools = sum(1 for t in tree.by_kind("tool") if t.parent_id == s.span_id)
        lines.append(
            f"  {s.name:<8} in={i:<7} out={o:<7}"
            f" tools={tools:<3} {s.duration_ms:8.0f}ms"
            f" total={a.get('tokens_total')}"
        )
    lines.append(
        f"  TOTAL    in={total_in:<7} out={total_out:<7} tokens={total_in + total_out}"
    )
    root = tree.root()
    lines.append(
        f"  warnings={len(root.attributes.get('warnings', []))}"
        f" exceeded={len(root.attributes.get('exceeded', []))}"
        f" stop_reason={root.attributes.get('stop_reason')}"
    )
    return "\n".join(lines)


__all__ = [
    "ContextAudit",
    "ContextBlock",
    "MAX_CONTEXT_CHARS",
    "Diagnosis",
    "FamilyStep",
    "GUARDRAIL_KINDS",
    "Lineage",
    "LineageStep",
    "SessionFamily",
    "REDACTED",
    "SENSITIVE_PATTERNS",
    "Span",
    "SpanTree",
    "context_audit",
    "derive_family",
    "derive_spans",
    "diagnose",
    "query_lineage",
    "read_log",
    "redact",
    "render_context",
    "render_context_blocks",
    "render_family",
    "render_guardrails",
    "render_terminal",
    "result_hash",
    "span",
    "sql_hash",
]
