"""A session is an append-only log of events; memory is its projection.

A message list records what was said. It cannot record turns that
produced no text, token spend, the stop reason, or where a crashed run
stood. The event log records facts as they complete — numbered, stamped,
never edited. Replay folds the log back into the state the loop needs,
so a message list is something derived, not something kept.

Schema version 2 added lifecycle_changed events and the cancelled /
error stop reasons. Version 3 added the structured error to tool_result
events. Version 4 adds the budget: budget_warning and budget_exceeded
events, cumulative totals in budget_updated, the budget on
session_started, and the budget_exceeded stop reason — a designed stop
like max_turns, not an error. Version 5 adds the long-session events:
clarified_term (a pin the compactor will not fold) and compacted (the
fold instruction itself — summary, pinned facts, window, spend). The
log never shrinks: replay applies the fold to the working set it
projects, and the folded originals stay in the message_added events
they were written with. Version 6 adds the planning events —
plan_created, step_started, step_done, replanned — and the plan_failed
stop reason. A planned run writes its plan lifecycle here while each
step's own conversation lives in its own session file; these events
are the trace of the walk, folded by replay as annotations, and the
plan_failed stop says which shape of ending it was. Version 7 adds
span_started and span_finished, the two boundaries host work writes
when it has no events of its own. They are annotations to replay — the
message list ignores them — but they are facts a trace can fold into a
nested span. Older logs still load and replay: the version field
shipped on day one is what makes that a decision instead of a
migration.

Version 8-10 added the dry-plan, repair and policy decisions as
annotations. Version 11 adds the interaction boundary:
clarification_requested (a question the loop is waiting on),
clarification_resolved (the user's answer, including an assumption),
grounding_checked (the verdict on one final answer) and
grounding_failed (a restatement request). The two new stop reasons —
needs_clarification and ungrounded — are designed stops like escalated:
the session ended because it must wait for a person, not because a
model call failed.

Version 12 adds the semantic SQL lane's two decisions as annotations:
semantic_sql_bound (a statement resolved against a policy-derived view,
carrying its plan signature) and semantic_sql_rejected (a classified
refusal from the reference gate). Both describe work that happened at
execution time; neither changes the message list. The loop reloads the
log on every turn, so an annotation the replay does not know is not a
missing trace detail — it stops the session outright.

Version 13 adds the recovery decisions. `recovery_started` names the
observed fault, `recovery_action` records the selected rung and its
cost, `recovery_settled` says whether the run recovered, `degraded`
carries the switches that were turned off, `checkpoint_taken` holds the
derived boundary, and `recovery_escalated` is the handoff. All six are
annotations: the recovery orchestrator sits outside the loop, so the
message list and the loop body are untouched. The ledger reads these
events back instead of keeping a counter, which is why no new stop
reason is needed.

Version 14 adds the governance surface. `principal_bound` stamps the
human actor at the session boundary, `approval_requested` /
`approval_granted` / `approval_denied` / `approval_expired` are the
whole lifecycle of a ticket, `refusal_recorded` is a classified stop,
and `redaction_applied` says which exit was masked. All seven are
annotations: the approval gate reads them back to derive a ticket's
state, so no second store exists to disagree with this log. Two new
stop reasons — needs_approval and refused — are designed stops like
needs_clarification: the session ended because a person must decide,
not because a model call failed. Reopening a waiting_approval session
clears the earlier stop, the same move a cancelled session makes.

Version 15 adds `grounding_skipped`: the answer boundary's note that
the slot discipline did not run because the session produced no result
cells (a schema-exploration turn has numbers, but none a query
returned). Like the other grounding verdicts it is an annotation; the
accompanying change of delivery is that an `ungrounded` stop now
carries the answer with its unsourced numbers named in the final,
instead of ending with nothing.

Version 16 adds `result_tables`: the sheets a run returned are written
to the log after `session_finished`, because the result frame that used
to be their only carrier is transient — a follow-up replays the log and
would otherwise show the earlier answer with no charts. The event is a
presentation record, not conversation state; `replay` ignores it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Literal

from agentdatum.budget import Budget
from agentdatum.compaction import apply_fold
from agentdatum.errors import IllegalTransitionError
from agentdatum.messages import Message, ToolCall, ToolError, ToolResult
from agentdatum.model import Usage

EventKind = Literal[
    "session_started",
    "message_added",
    "clarified_term",
    "tool_called",
    "tool_result",
    "dry_plan_failed",
    "repair_attempt",
    "lesson_recalled",
    "lesson_learned",
    "repair_escalated",
    "subject_bound",
    "policy_denied",
    "clarification_requested",
    "clarification_resolved",
    "grounding_checked",
    "grounding_failed",
    "grounding_skipped",
    "semantic_sql_bound",
    "semantic_sql_rejected",
    "recovery_started",
    "recovery_action",
    "recovery_settled",
    "recovery_escalated",
    "checkpoint_taken",
    "degraded",
    "principal_bound",
    "approval_requested",
    "approval_granted",
    "approval_denied",
    "approval_expired",
    "refusal_recorded",
    "redaction_applied",
    "budget_updated",
    "budget_warning",
    "budget_exceeded",
    "lifecycle_changed",
    "result_tables",
    "compacted",
    "plan_created",
    "step_started",
    "step_done",
    "replanned",
    "span_started",
    "span_finished",
    "session_finished",
]

SCHEMA_VERSION = 16
# Readers accept every version they know how to fold; writers emit the
# current one. Anything outside this tuple fails loudly on load.
SUPPORTED_VERSIONS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16)
DEFAULT_SESSIONS = Path(__file__).resolve().parent.parent / "var" / "sessions"

Stopped = Literal[
    "running",
    "answered",
    "max_turns",
    "budget_exceeded",
    "cancelled",
    "error",
    "plan_failed",
    "escalated",
    "needs_clarification",
    "ungrounded",
    "needs_approval",
    "refused",
]


class Lifecycle(Enum):
    """Where the run stands. Written by the loop as it moves, never
    inferred afterwards."""

    idle = "idle"
    running = "running"
    waiting_tool = "waiting_tool"
    waiting_approval = "waiting_approval"  # a person must decide, not a model
    done = "done"  # a designed stop: answered, or budget spent
    error = "error"
    cancelled = "cancelled"


# The transition table is the state machine; everything else only reads
# it. cancelled -> running exists because resuming a cancelled session
# is exactly that move. waiting_approval -> running is the same move
# after a grant: the suspended call is re-dispatched from the log.
TRANSITIONS: dict[Lifecycle, frozenset[Lifecycle]] = {
    Lifecycle.idle: frozenset({Lifecycle.running}),
    Lifecycle.running: frozenset(
        {
            Lifecycle.waiting_tool,
            Lifecycle.waiting_approval,
            Lifecycle.done,
            Lifecycle.error,
            Lifecycle.cancelled,
        }
    ),
    Lifecycle.waiting_tool: frozenset(
        # done is reachable from here because the budget can stop the
        # run mid-tool-phase: the stop point moved inside the tool
        # section, so the table grew the edge. waiting_approval is here
        # because the gate sits at dispatch, inside the tool phase.
        {
            Lifecycle.running,
            Lifecycle.waiting_approval,
            Lifecycle.done,
            Lifecycle.error,
            Lifecycle.cancelled,
        }
    ),
    Lifecycle.waiting_approval: frozenset({Lifecycle.running, Lifecycle.done}),
    # done reopens because a conversation is a session that ends when
    # the user stops asking, not when one question is answered: the
    # follow-up is exactly this move.
    Lifecycle.done: frozenset({Lifecycle.running}),
    Lifecycle.error: frozenset(),
    Lifecycle.cancelled: frozenset({Lifecycle.running}),
}


def now_utc() -> datetime:
    return datetime.now(UTC)


def step_clock(t0: datetime) -> Callable[[], datetime]:
    """Deterministic clock: one tick per call, one second apart.

    Wall time differs between runs by definition; a clock that advances
    only when asked lets two runs stamp identical timestamps and makes
    byte-level comparison of logs meaningful.
    """
    ticks = 0

    def tick() -> datetime:
        nonlocal ticks
        ticks += 1
        return t0 + timedelta(seconds=ticks)

    return tick


@dataclass(frozen=True)
class Event:
    """One fact that happened. seq and ts are assigned on append."""

    seq: int
    kind: EventKind
    ts: str  # ISO-8601; wall time is metadata, never compared across runs
    payload: dict
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "ts": self.ts,
            "payload": self.payload,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, rec: dict) -> Event:
        version = rec.get("schema_version")
        if version not in SUPPORTED_VERSIONS:
            # A log from an unknown schema version must fail loudly, not
            # be silently mis-folded by this replay.
            raise ValueError(f"unsupported event schema_version: {version!r}")
        return cls(
            rec["seq"], rec["kind"], rec["ts"], rec["payload"], rec["schema_version"]
        )


@dataclass(frozen=True)
class AgentState:
    """Everything the loop needs, folded out of the log."""

    question: str | None
    qid: str | None
    max_turns: int | None
    messages: list[Message]
    usage: Usage
    turns_used: int
    stopped: Stopped
    final: str | None
    lifecycle: Lifecycle | None  # None for version-1 logs: no traces were written
    error: str | None  # set on error stops: what the run died of
    budget: Budget | None  # None for logs older than version 4
    tokens_total: int  # cumulative, from the last budget_updated snapshot
    tool_calls_used: int  # counted from tool_called events
    warned: frozenset[str]  # dimensions whose warning already fired
    pinned: tuple[str, ...] = ()  # clarified facts, from clarified_term events


def message_payload(m: Message) -> dict:
    return {
        "kind": m.kind,
        "text": m.text,
        "tool_call": asdict(m.tool_call) if m.tool_call else None,
        "tool_result": asdict(m.tool_result) if m.tool_result else None,
    }


def _tool_result_from(payload: dict) -> ToolResult:
    # Logs older than version 3 carry no error key; None is the honest
    # fold for them — an error they never structured.
    error = payload.get("error")
    return ToolResult(
        payload["id"],
        payload["ok"],
        payload["output"],
        ToolError(**error) if error else None,
    )


def _message_from(payload: dict) -> Message:
    call = payload.get("tool_call")
    result = payload.get("tool_result")
    return Message(
        payload["kind"],
        text=payload.get("text"),
        tool_call=ToolCall(**call) if call else None,
        tool_result=_tool_result_from(result) if result else None,
    )


class Session:
    """In-memory event list with optional write-through persistence.

    append is the only mutation: it numbers the event, stamps it, and
    hands it to the sink — one event is the unit of durability.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        sink: Callable[[Event], None] | None = None,
        events: list[Event] | None = None,
    ) -> None:
        self._events: list[Event] = list(events or [])
        self._clock = clock or now_utc
        self._sink = sink

    @property
    def events(self) -> list[Event]:
        return list(self._events)

    def append(self, kind: EventKind, payload: dict) -> Event:
        event = Event(len(self._events) + 1, kind, self._clock().isoformat(), payload)
        self._events.append(event)
        if self._sink is not None:
            self._sink(event)
        return event

    def replay(self) -> AgentState:
        """Fold the log into the loop state. The log is the only input."""
        question = qid = max_turns = final = error = None
        stopped: Stopped = "running"
        lifecycle: Lifecycle | None = None
        messages: list[Message] = []
        usage = Usage()
        turns_used = 0
        budget: Budget | None = None
        tokens_total = 0
        tool_calls_used = 0
        warned: set[str] = set()
        pinned: list[str] = []
        for expected, event in enumerate(self._events, start=1):
            if event.seq != expected:
                # A gap means the log was edited or torn; folding on would
                # rebuild a state that never existed.
                raise ValueError(
                    f"log is not contiguous: expected seq {expected},"
                    f" found {event.seq} ({event.kind})"
                )
            match event.kind:
                case "session_started":
                    question = event.payload["question"]
                    qid = event.payload["qid"]
                    max_turns = event.payload["max_turns"]
                    if "budget" in event.payload:
                        budget = Budget(**event.payload["budget"])
                case "message_added":
                    m = _message_from(event.payload)
                    messages.append(m)
                    # A follow-up may carry its own qid: scripted replay
                    # keys turns per question, and a session with many
                    # questions speaks with many qids.
                    if m.kind == "user" and event.payload.get("qid"):
                        qid = event.payload["qid"]
                case "clarified_term":
                    # The pin: a caliber the user confirmed. It rides
                    # every fold marker verbatim and outlives the turns
                    # that established it.
                    pinned.append(event.payload["fact"])
                case "tool_called":
                    messages.append(
                        Message(
                            "tool_call",
                            tool_call=ToolCall(
                                event.payload["id"],
                                event.payload["name"],
                                event.payload["args"],
                            ),
                        )
                    )
                    tool_calls_used += 1
                case "tool_result":
                    messages.append(
                        Message(
                            "tool_result",
                            tool_result=_tool_result_from(event.payload),
                        )
                    )
                case "budget_updated":
                    usage = Usage(
                        usage.input_tokens + event.payload["input_tokens"],
                        usage.output_tokens + event.payload["output_tokens"],
                    )
                    turns_used += 1
                    # Version 4 writes the running total; older logs never
                    # estimated, so their reported usage is the total.
                    tokens_total = event.payload.get(
                        "tokens_total",
                        usage.input_tokens + usage.output_tokens,
                    )
                case "budget_warning":
                    warned.add(event.payload["dimension"])
                case "budget_exceeded":
                    pass  # the stop reason below carries the dimension
                case "lifecycle_changed":
                    move = (
                        Lifecycle(event.payload["from"]),
                        Lifecycle(event.payload["to"]),
                    )
                    if move[1] not in TRANSITIONS[move[0]]:
                        # The fold audits the trace: a move the table
                        # forbids means the log, not the loop, wrote it.
                        raise IllegalTransitionError(
                            f"{move[0].value} -> {move[1].value}"
                        )
                    if move in (
                        (Lifecycle.cancelled, Lifecycle.running),
                        (Lifecycle.done, Lifecycle.running),
                        (Lifecycle.waiting_approval, Lifecycle.running),
                    ):
                        # Reopening a session: a cancel was an ending, not
                        # the ending — and so was an answer or a suspended
                        # approval. The earlier session_finished stays in
                        # the log; the fold clears its effect instead of
                        # editing it away.
                        stopped = "running"
                        final = None
                    lifecycle = move[1]
                case "compacted":
                    payload = event.payload
                    tokens_total += payload.get("summary_input_tokens", 0)
                    tokens_total += payload.get("summary_output_tokens", 0)
                    if not payload.get("failed"):
                        # The fold instruction: replay applies it to the
                        # working set exactly as the runtime did. The
                        # originals stay put in their message_added
                        # events — the log is the auditor's copy.
                        messages = apply_fold(
                            messages,
                            summary=payload["summary"],
                            pinned=tuple(payload.get("pinned", ())),
                            level=payload["level"],
                            recent_k=payload["recent_k"],
                        )
                case (
                    "plan_created"
                    | "step_started"
                    | "step_done"
                    | "replanned"
                    | "span_started"
                    | "span_finished"
                    | "dry_plan_failed"
                    | "repair_attempt"
                    | "lesson_recalled"
                    | "lesson_learned"
                    | "repair_escalated"
                    | "subject_bound"
                    | "policy_denied"
                    | "clarification_requested"
                    | "clarification_resolved"
                    | "grounding_checked"
                    | "grounding_failed"
                    | "grounding_skipped"
                    | "semantic_sql_bound"
                    | "semantic_sql_rejected"
                    | "recovery_started"
                    | "recovery_action"
                    | "recovery_settled"
                    | "recovery_escalated"
                    | "checkpoint_taken"
                    | "degraded"
                    | "principal_bound"
                    | "approval_requested"
                    | "approval_granted"
                    | "approval_denied"
                    | "approval_expired"
                    | "refusal_recorded"
                    | "redaction_applied"
                ):
                    # Annotations, not conversation. The plan walk, the
                    # host's span boundaries, a dry-plan refusal, the
                    # repair and policy decisions, a pending question,
                    # a grounding verdict, the SQL lane's two binding
                    # decisions and the six recovery facts all describe
                    # work that happened; none changes the message list.
                    # A trace reads them;
                    # replay must not fold them into what was said. The
                    # instruction a refusal or a restatement injects is
                    # a message_added, not one of these — the model did
                    # see that one.
                    pass
                case "session_finished":
                    stopped = event.payload["stopped"]
                    final = event.payload["final"]
                    error = event.payload.get("error")
                case "result_tables":
                    # A presentation record of the sheets a run produced,
                    # appended after session_finished so a replay/followup
                    # can restore the tables the live result frame carried.
                    # It is not loop state: replay must not fold it into
                    # the message list or the answer.
                    pass
                case _:
                    raise ValueError(f"unknown event kind: {event.kind!r}")
        return AgentState(
            question,
            qid,
            max_turns,
            messages,
            usage,
            turns_used,
            stopped,
            final,
            lifecycle,
            error,
            budget,
            tokens_total,
            tool_calls_used,
            frozenset(warned),
            tuple(pinned),
        )


class SessionStore:
    """JSONL persistence: one session per file, one event per line.

    Each append opens, writes, and closes — slower than a held handle,
    but no handle can outlive a crash and leave an unflushed tail.
    """

    def __init__(self, root: Path | None = None) -> None:
        self._root = Path(root) if root is not None else DEFAULT_SESSIONS

    @property
    def root(self) -> Path:
        # A reader that folds every session needs the directory, not a
        # per-session path. Exposing it read-only keeps the log layout
        # in one place (ch15's trace and ch25's ledger both use it).
        return self._root

    def path(self, session_id: str) -> Path:
        return self._root / f"{session_id}.jsonl"

    def _sink(self, path: Path) -> Callable[[Event], None]:
        def write(event: Event) -> None:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")

        return write

    def create(
        self, session_id: str, *, clock: Callable[[], datetime] | None = None
    ) -> Session:
        path = self.path(session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            # Append-only applies to names too: a reused id would splice
            # two runs into one log.
            raise FileExistsError(f"session {session_id!r} already exists")
        return Session(clock=clock, sink=self._sink(path))

    def load(
        self, session_id: str, *, clock: Callable[[], datetime] | None = None
    ) -> Session:
        path = self.path(session_id)
        events = [
            Event.from_dict(json.loads(line))
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return Session(clock=clock, events=events, sink=self._sink(path))


def strip_ts(session: Session) -> list[tuple[int, str, dict]]:
    """Events as comparable facts: seq, kind, payload — time excluded.

    Two runs of the same script never share wall time; they do share
    facts, and fact equality is what "same trajectory" means.
    """
    return [(e.seq, e.kind, e.payload) for e in session.events]


__all__ = [
    "AgentState",
    "Event",
    "EventKind",
    "Lifecycle",
    "SCHEMA_VERSION",
    "Session",
    "SessionStore",
    "TRANSITIONS",
    "message_payload",
    "now_utc",
    "step_clock",
    "strip_ts",
]
