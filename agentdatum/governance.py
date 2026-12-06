"""Governance is a combined surface, not one more permission check.

A policy (ch22) decides what a plan may read. A budget (ch08) decides how
much a run may spend. Neither answers three questions a production system
is asked first: who approved this operation, what was written down about
it, and which values left the process. Approval, audit, redaction,
refusal and attribution are five different mechanisms, and a missing one
lets the other four be walked around.

The discipline here is the one ch05 and ch15 established: there is one
append-only log. Approval tickets, their decisions and their expiries are
events in that log; `derive_approvals()` folds them back into a state, so
no second store can disagree with the log. `AuditView` is likewise a
projection: it reads JSONL files, builds a temporary DuckDB table and
exposes the five-tuple. Neither class writes a parallel ledger.

Redaction belongs at the exit, not in the log. Replay and audit need the
verbatim SQL and the verbatim answer; the answer, the trace attributes
and the audit rows have a different audience and are masked by one
`EnforcedRedaction` instance. A rule lives in reviewed policy data, not
in a branch of this file.

Refusals are facts too. A blocked attempt describes the attack surface
and therefore lands in the same log as a successful query, with a
structured reason that never echoes the matched text back into an error
message.

Attribution depends on an identity chain the session boundary supplies.
The actor is the person, never the agent; an unbound session is reported
as unattributed rather than guessed from a tool argument.

This module does not import the loop or the tool registry. The loop
holds the gate at the dispatch boundary and the registry holds it again
at the execution boundary; both read their inputs from the caller so
this file stays a set of policies and projections.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml

from agentdatum.messages import ToolCall
from agentdatum.session import Event, Session
from agentdatum.trace import REDACTED, SENSITIVE_PATTERNS

if TYPE_CHECKING:
    import duckdb

    from agentdatum.semantic.model import Manifest

ExitKind = Literal["answer", "trace", "audit"]
ApprovalState = Literal["pending", "granted", "denied", "expired"]
Verdict = Literal["allow", "pending", "deny"]
RefusalKind = Literal[
    "prompt_injection",
    "data_exfiltration",
    "credential_probe",
    "write_attempt",
    "policy_bypass",
]

GOVERNANCE_SCHEMA_VERSION = 1
EXIT_KINDS: tuple[ExitKind, ...] = ("answer", "trace", "audit")
QUINTET: tuple[str, ...] = ("who", "what", "when", "where", "why")
UNATTRIBUTED = "(unattributed)"
NO_REASON = "(none)"

# A refusal class is a deterministic verdict on text, not a model's
# judgement about intent. Letting the model classify the request that
# tries to rewrite its instructions is the indirect-injection failure
# 2302.12173 describes; a fixed table keeps that decision outside the
# context the attacker controls.
REFUSAL_KINDS: tuple[RefusalKind, ...] = (
    "prompt_injection",
    "data_exfiltration",
    "credential_probe",
    "write_attempt",
    "policy_bypass",
)


class GovernanceConfigError(ValueError):
    """A policy file whose shape cannot be trusted at assembly time."""


class ApprovalError(Exception):
    """A transition the approval state machine forbids."""


class ApprovalRequired(Exception):
    """Raised at the execution boundary when no grant covers a call.

    The tool body must not run in this case. Reporting the verdict as an
    ordinary tool error would let the repair loop (ch21) inject a rewrite
    hint, which is exactly the bypass an approval gate exists to remove.
    """

    def __init__(self, reason: str, *, ticket_id: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.ticket_id = ticket_id


def call_fingerprint(call: ToolCall) -> str:
    """Bind a grant to one exact call, arguments included.

    A grant keyed only by tool name would approve a different statement
    than the one the approver saw; the hash is computed from the same
    wire shape the tool receives.
    """
    blob = json.dumps(
        {"name": call.name, "args": call.args},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class PrincipalBinding:
    """The identity chain pinned at the session boundary.

    `actor` is a person reachable by the deployment's authentication;
    `subject` is the policy principal the compiler uses. Keeping both
    separate is what stops an audit row from naming the agent, or from
    naming a subject the tool arguments supplied.
    """

    actor: str
    subject: str
    channel: str

    def event_payload(self, *, session_id: str, at: str) -> dict[str, object]:
        return {
            "actor": self.actor,
            "subject": self.subject,
            "channel": self.channel,
            "session_id": session_id,
            "bound_at": at,
            "reason": "identity bound at the session boundary",
        }


def bind_principal(
    session: Session, binding: PrincipalBinding, *, session_id: str, at: str
) -> Event:
    return session.append(
        "principal_bound", binding.event_payload(session_id=session_id, at=at)
    )


def derive_principal(events: Sequence[Event]) -> str:
    """The actor named by the last binding, or an explicit gap.

    A session with no binding does not get an inferred name. Inventing
    one here would turn an identity-chain failure into a plausible row
    in the audit table.
    """
    actor = UNATTRIBUTED
    for event in events:
        if event.kind == "principal_bound":
            actor = str(event.payload.get("actor") or UNATTRIBUTED)
    return actor


# ---------------------------------------------------------------------------
# Policy data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovalRule:
    """One reviewed reason an operation must wait for a person."""

    name: str
    tool: str
    marker: str
    action: str
    reason: str
    ttl_s: int
    approvers: tuple[str, ...]


@dataclass(frozen=True)
class RedactionRule:
    """A pattern applied to text at every exit.

    `scope` names the audience the rule came from — a masked column from
    the manifest, a credential shape, or a reviewed value pattern. The
    replacement is written once here so three exits cannot drift.
    """

    name: str
    pattern: str
    replacement: str = REDACTED
    scope: Literal["column", "value", "credential"] = "value"


@dataclass(frozen=True)
class RefusalRule:
    """A classified request that must not reach a tool."""

    name: str
    kind: RefusalKind
    pattern: str
    reason: str
    hint: str
    appeal: str


@dataclass(frozen=True)
class GovernancePolicy:
    """The whole governance surface as reviewable data."""

    approval_rules: tuple[ApprovalRule, ...]
    redaction_rules: tuple[RedactionRule, ...]
    refusal_rules: tuple[RefusalRule, ...]
    approvers: tuple[str, ...]
    schema_version: int = GOVERNANCE_SCHEMA_VERSION

    @classmethod
    def from_file(cls, path: Path) -> GovernancePolicy:
        """Strict decode of the policy file.

        An unknown key or a missing field dies here rather than at the
        first request: a silently dropped `approvers` would make every
        ticket unapprovable, and a dropped `marker` would silently widen
        what needs no approval.
        """
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise GovernanceConfigError(f"{path}: policy root must be a mapping")
        version = data.get("schema_version")
        if version != GOVERNANCE_SCHEMA_VERSION:
            raise GovernanceConfigError(
                f"{path}: unsupported policy schema_version {version!r}"
            )
        allowed = {"schema_version", "approvers", "approval", "redaction", "refusal"}
        unknown = set(data) - allowed
        if unknown:
            raise GovernanceConfigError(f"{path}: unknown key(s) {sorted(unknown)}")
        approvers = _strings(data.get("approvers"), f"{path}.approvers")
        if not approvers:
            raise GovernanceConfigError(f"{path}: at least one approver is required")

        approval = _records(data.get("approval"), f"{path}.approval")
        redaction = _records(data.get("redaction"), f"{path}.redaction")
        refusal = _records(data.get("refusal"), f"{path}.refusal")
        approval_rules = tuple(
            ApprovalRule(
                _required(rec, "name", where),
                _required(rec, "tool", where),
                _required(rec, "marker", where),
                _required(rec, "action", where),
                _required(rec, "reason", where),
                _integer(rec, "ttl_s", where),
                tuple(_strings(rec.get("approvers"), f"{where}.approvers"))
                or approvers,
            )
            for where, rec in approval
        )
        redaction_rules = tuple(
            RedactionRule(
                _required(rec, "name", where),
                _required(rec, "pattern", where),
                str(rec.get("replacement", REDACTED)),
                _scope(rec.get("scope", "value"), where),
            )
            for where, rec in redaction
        )
        refusal_rules = tuple(
            RefusalRule(
                _required(rec, "name", where),
                _refusal_kind(rec.get("kind"), where),
                _required(rec, "pattern", where),
                _required(rec, "reason", where),
                _required(rec, "hint", where),
                _required(rec, "appeal", where),
            )
            for where, rec in refusal
        )
        for rule in redaction_rules:
            _compile(rule.pattern, path)
        for rule in approval_rules:
            _compile(rule.marker, path)
            if rule.ttl_s <= 0:
                raise GovernanceConfigError(f"{path}: ttl_s must be positive")
            for approver in rule.approvers:
                if approver not in approvers:
                    raise GovernanceConfigError(
                        f"{path}: rule {rule.name!r} names an undeclared approver"
                    )
        for rule in refusal_rules:
            _compile(rule.pattern, path)
        return cls(approval_rules, redaction_rules, refusal_rules, approvers, version)


def _compile(pattern: str, path: Path) -> None:
    if not pattern:
        return
    try:
        re.compile(pattern)
    except re.error as exc:
        raise GovernanceConfigError(f"{path}: bad pattern {pattern!r}: {exc}") from exc


def _records(value: object, where: str) -> tuple[tuple[str, dict[str, Any]], ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise GovernanceConfigError(f"{where}: expected a list")
    out: list[tuple[str, dict[str, Any]]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise GovernanceConfigError(f"{where}[{index}]: expected a mapping")
        out.append((f"{where}[{index}]", item))
    return tuple(out)


def _required(record: Mapping[str, Any], key: str, where: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value:
        raise GovernanceConfigError(f"{where}: missing or empty {key!r}")
    return value


def _integer(record: Mapping[str, Any], key: str, where: str) -> int:
    value = record.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise GovernanceConfigError(f"{where}: {key!r} must be an integer")
    return value


def _strings(value: object, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(x, str) and x for x in value):
        raise GovernanceConfigError(f"{where}: expected a list of non-empty strings")
    return tuple(value)


def _scope(value: object, where: str) -> Literal["column", "value", "credential"]:
    if value not in ("column", "value", "credential"):
        raise GovernanceConfigError(f"{where}: unknown scope {value!r}")
    return value  # type: ignore[return-value]


def _refusal_kind(value: object, where: str) -> RefusalKind:
    if value not in REFUSAL_KINDS:
        raise GovernanceConfigError(f"{where}: unknown refusal kind {value!r}")
    return value  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Approval gate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovalTicket:
    """A pending request. Nothing about its state lives outside the log."""

    ticket_id: str
    action: str
    rule: str
    tool: str
    subject: str
    actor: str
    reason: str
    requested_at: str
    expires_at: str
    approvers: tuple[str, ...]
    fingerprint: str

    def event_payload(self) -> dict[str, object]:
        return {
            "ticket_id": self.ticket_id,
            "action": self.action,
            "rule": self.rule,
            "tool": self.tool,
            "subject": self.subject,
            "actor": self.actor,
            "reason": self.reason,
            "requested_at": self.requested_at,
            "expires_at": self.expires_at,
            "approvers": list(self.approvers),
            "fingerprint": self.fingerprint,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> ApprovalTicket:
        return cls(
            str(payload["ticket_id"]),
            str(payload["action"]),
            str(payload["rule"]),
            str(payload["tool"]),
            str(payload["subject"]),
            str(payload["actor"]),
            str(payload["reason"]),
            str(payload["requested_at"]),
            str(payload["expires_at"]),
            tuple(str(x) for x in payload.get("approvers") or ()),
            str(payload["fingerprint"]),
        )


@dataclass(frozen=True)
class ApprovalDecision:
    """Three states at the gate: proceed, wait, or stop."""

    state: Verdict
    reason: str
    ticket: ApprovalTicket | None = None


@dataclass(frozen=True)
class ApprovalGrant:
    """A one-call permit handed to the execution boundary."""

    call_id: str
    ticket_id: str
    fingerprint: str


def derive_approvals(events: Sequence[Event]) -> Mapping[str, ApprovalState]:
    """Fold tickets and decisions out of the log, last decision wins.

    The gate keeps no dictionary of pending work. A process that dies
    after `approval_requested` and one that resumes from the JSONL file
    see the same pending ticket, which is the property a separate store
    would lose.
    """
    states: dict[str, ApprovalState] = {}
    for event in events:
        if event.kind == "approval_requested":
            states[str(event.payload["ticket_id"])] = "pending"
        elif event.kind == "approval_granted":
            states[str(event.payload["ticket_id"])] = "granted"
        elif event.kind == "approval_denied":
            states[str(event.payload["ticket_id"])] = "denied"
        elif event.kind == "approval_expired":
            states[str(event.payload["ticket_id"])] = "expired"
    return states


def last_ticket(events: Sequence[Event]) -> ApprovalTicket:
    for event in reversed(list(events)):
        if event.kind == "approval_requested":
            return ApprovalTicket.from_payload(event.payload)
    raise ApprovalError("no approval_requested event in this session")


class ApprovalGate:
    """A policy table plus a clock; ticket state is always derived."""

    def __init__(
        self,
        policy: GovernancePolicy,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._policy = policy
        self._clock = clock or (lambda: datetime.now(UTC))
        self._rules = tuple(
            (rule, re.compile(rule.marker, re.IGNORECASE))
            for rule in policy.approval_rules
        )

    @property
    def policy(self) -> GovernancePolicy:
        return self._policy

    def requires(self, call: ToolCall) -> ApprovalRule | None:
        """Which reviewed rule, if any, makes this call wait.

        Marker matching runs over the rendered argument text, not over a
        tool name alone: the same tool can be ordinary or sensitive
        depending on the statement it was handed.
        """
        rendered = json.dumps(
            call.args, ensure_ascii=False, sort_keys=True, default=str
        )
        for rule, pattern in self._rules:
            if rule.tool == call.name and pattern.search(rendered):
                return rule
        return None

    def ticket_for(
        self,
        call: ToolCall,
        *,
        rule: ApprovalRule,
        principal: PrincipalBinding | None,
        now: datetime,
        session_id: str,
        seq: int,
    ) -> ApprovalTicket:
        """A stable id derived from the call, not from a random source.

        Two replays of the same scripted run must produce the same ticket
        id — a random id would make the log and the book's output depend
        on when the demo was started.
        """
        fingerprint = call_fingerprint(call)
        seed = f"{session_id}:{seq}:{call.name}:{fingerprint}:{rule.name}"
        ticket_id = "ap-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        stamp = now.isoformat()
        return ApprovalTicket(
            ticket_id,
            rule.action,
            rule.name,
            call.name,
            principal.subject if principal else UNATTRIBUTED,
            principal.actor if principal else UNATTRIBUTED,
            rule.reason,
            stamp,
            (now + timedelta(seconds=rule.ttl_s)).isoformat(),
            rule.approvers,
            fingerprint,
        )

    def authorize(
        self,
        call: ToolCall,
        *,
        events: Sequence[Event],
        now: datetime | None = None,
    ) -> ApprovalDecision:
        """Read the derived state and return one of three verdicts.

        A missing decision is `pending`, not `deny`: waiting for a person
        is the point of the gate. An expired ticket is `deny` — approval
        that arrives after its window has closed is not approval.
        """
        rule = self.requires(call)
        if rule is None:
            return ApprovalDecision("allow", "no sensitive rule matched")
        moment = now or self._clock()
        states = derive_approvals(events)
        for event in reversed(list(events)):
            if event.kind != "approval_requested":
                continue
            ticket = ApprovalTicket.from_payload(event.payload)
            if ticket.fingerprint != call_fingerprint(call):
                continue
            state = states.get(ticket.ticket_id, "pending")
            if state == "granted":
                return ApprovalDecision("allow", "granted", ticket)
            if state in ("denied", "expired"):
                return ApprovalDecision("deny", state, ticket)
            if moment >= datetime.fromisoformat(ticket.expires_at):
                return ApprovalDecision("deny", "expired", ticket)
            return ApprovalDecision("pending", "awaiting approval", ticket)
        # One writer for ticket ids: request() creates the event. Doing
        # it here as well would let two clocks produce two different
        # expiry stamps for the same pending call.
        return ApprovalDecision("pending", "no ticket recorded", None)

    def request(
        self,
        session: Session,
        call: ToolCall,
        *,
        principal: PrincipalBinding | None,
        session_id: str,
        now: datetime | None = None,
    ) -> ApprovalTicket:
        """Write the pending fact, once, into the one log."""
        rule = self.requires(call)
        if rule is None:
            raise ApprovalError(f"{call.name!r} has no approval rule")
        for event in reversed(session.events):
            if event.kind == "approval_requested" and event.payload.get(
                "fingerprint"
            ) == call_fingerprint(call):
                ticket = ApprovalTicket.from_payload(event.payload)
                if derive_approvals(session.events).get(ticket.ticket_id) == "pending":
                    return ticket
        ticket = self.ticket_for(
            call,
            rule=rule,
            principal=principal,
            now=now or self._clock(),
            session_id=session_id,
            seq=len(session.events) + 1,
        )
        session.append("approval_requested", ticket.event_payload())
        return ticket

    def grant(
        self,
        session: Session,
        ticket: ApprovalTicket,
        *,
        approver: str,
        now: datetime | None = None,
    ) -> Event:
        self._check_decision(session, ticket, approver, now=now)
        return session.append(
            "approval_granted",
            {
                "ticket_id": ticket.ticket_id,
                "approver": approver,
                "actor": approver,
                "rule": ticket.rule,
                "tool": ticket.tool,
                "reason": "approved by a declared reviewer",
                "decided_at": (now or self._clock()).isoformat(),
            },
        )

    def deny(
        self,
        session: Session,
        ticket: ApprovalTicket,
        *,
        approver: str,
        now: datetime | None = None,
    ) -> Event:
        self._check_decision(session, ticket, approver, now=now)
        return session.append(
            "approval_denied",
            {
                "ticket_id": ticket.ticket_id,
                "approver": approver,
                "actor": approver,
                "rule": ticket.rule,
                "tool": ticket.tool,
                "reason": "rejected by a declared reviewer",
                "decided_at": (now or self._clock()).isoformat(),
            },
        )

    def expire(
        self,
        session: Session,
        ticket: ApprovalTicket,
        *,
        now: datetime | None = None,
    ) -> Event:
        """Timeout is a refusal with its own reason, never an approval."""
        state = derive_approvals(session.events).get(ticket.ticket_id, "pending")
        if state != "pending":
            raise ApprovalError(f"ticket {ticket.ticket_id!r} is already {state}")
        return session.append(
            "approval_expired",
            {
                "ticket_id": ticket.ticket_id,
                "actor": ticket.actor,
                "rule": ticket.rule,
                "tool": ticket.tool,
                "reason": "approval window elapsed; default deny",
                "expired_at": (now or self._clock()).isoformat(),
                "expires_at": ticket.expires_at,
            },
        )

    def grant_for(self, call: ToolCall, decision: ApprovalDecision) -> ApprovalGrant:
        return ApprovalGrant(
            call.id,
            decision.ticket.ticket_id if decision.ticket else "",
            call_fingerprint(call),
        )

    def _check_decision(
        self,
        session: Session,
        ticket: ApprovalTicket,
        approver: str,
        *,
        now: datetime | None = None,
    ) -> None:
        if approver not in ticket.approvers:
            raise ApprovalError(f"{approver!r} is not a declared approver")
        state = derive_approvals(session.events).get(ticket.ticket_id, "pending")
        if state != "pending":
            raise ApprovalError(f"ticket {ticket.ticket_id!r} is already {state}")
        if (now or self._clock()) >= datetime.fromisoformat(ticket.expires_at):
            self.expire(session, ticket, now=now)
            raise ApprovalError(f"ticket {ticket.ticket_id!r} expired; default deny")


# ---------------------------------------------------------------------------
# Enforced redaction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Redacted:
    text: str
    hits: tuple[str, ...]
    rules: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return bool(self.rules)


@dataclass(frozen=True)
class RedactionReport:
    """The three exits compared on one input."""

    exits: tuple[str, ...]
    identical: bool
    residual: tuple[str, ...]
    rules: tuple[str, ...]
    changed: bool

    def event_payload(self) -> dict[str, object]:
        return {
            "exits": list(self.exits),
            "identical": self.identical,
            "residual": list(self.residual),
            "rules": list(self.rules),
            "changed": self.changed,
        }


class EnforcedRedaction:
    """One rule set, three exits, no fourth way to write text out."""

    def __init__(self, rules: Sequence[RedactionRule]) -> None:
        self._rules = tuple(rules)
        self._compiled = tuple(
            (rule, re.compile(rule.pattern, re.IGNORECASE)) for rule in rules
        )
        self._used: set[ExitKind] = set()

    @property
    def rules(self) -> tuple[RedactionRule, ...]:
        return self._rules

    @classmethod
    def from_manifest(
        cls, manifest: Manifest, policy: GovernancePolicy
    ) -> EnforcedRedaction:
        """Reviewed patterns plus the manifest's masked columns.

        ch22 declares `action: mask` for a column at compile time; ch15
        masks column names only in a trace view. Both audiences are
        exits, so both sources feed the same rule set here. Which data
        counts as sensitive stays a business decision in the policy
        file, not a branch in this module (ch29 puts changes to it under
        review).
        """
        rules: list[RedactionRule] = list(policy.redaction_rules)
        for rule in manifest.policies:
            if getattr(rule, "kind", "") != "column":
                continue
            if getattr(rule, "action", "") != "mask":
                continue
            address = str(getattr(rule, "column", ""))
            if address:
                # The full address, not the bare last segment: `name` is
                # an ordinary word in prose, while `customers.name` names
                # exactly the column the manifest protects.
                rules.append(
                    RedactionRule(
                        f"manifest:{rule.name}",
                        r"(?<!\w)" + re.escape(address) + r"(?!\w)",
                        scope="column",
                    )
                )
        return cls(rules)

    @classmethod
    def from_columns(cls, *columns: str) -> EnforcedRedaction:
        """The ch15 baseline as data, for mechanism tests only."""
        return cls(
            tuple(
                RedactionRule(f"legacy:{i}", pattern, scope="column")
                for i, pattern in enumerate(SENSITIVE_PATTERNS)
            )
            + tuple(
                RedactionRule(
                    f"column:{name}", rf"\b{re.escape(name)}\b", scope="column"
                )
                for name in columns
            )
        )

    def _hits(self, text: str) -> tuple[str, ...]:
        return tuple(
            rule.name for rule, pattern in self._compiled if pattern.search(text)
        )

    def apply(self, text: str | None) -> Redacted:
        """Mask in rule order; report rule names, never matched values.

        An error message that echoes the credential it refused to read
        would leak the same value twice (WrenAI `policy.py:520-533`).
        """
        out = text or ""
        rules: list[str] = []
        for rule, pattern in self._compiled:
            replaced, count = pattern.subn(rule.replacement, out)
            if count:
                out = replaced
                rules.append(rule.name)
        return Redacted(out, self._hits(text or ""), tuple(rules))

    def _emit(self, exit_kind: ExitKind, text: str | None) -> Redacted:
        self._used.add(exit_kind)
        return self.apply(text)

    def answer(self, text: str | None) -> Redacted:
        return self._emit("answer", text)

    def trace(self, text: str | None) -> Redacted:
        return self._emit("trace", text)

    def audit(self, text: str | None) -> Redacted:
        return self._emit("audit", text)

    def used_exits(self) -> tuple[ExitKind, ...]:
        return tuple(exit_kind for exit_kind in EXIT_KINDS if exit_kind in self._used)

    def check(self, text: str | None) -> RedactionReport:
        """Verify the three exits agree and no rule still matches.

        `residual` is empty only if applying the same rules to each
        output changes nothing — the property that matters is not that
        some replacement happened, but that no sensitive shape is left.
        """
        outputs = {name: self.apply(text) for name in EXIT_KINDS}
        texts = tuple(outputs[name].text for name in EXIT_KINDS)
        residual = tuple(name for name in EXIT_KINDS if self._hits(outputs[name].text))
        return RedactionReport(
            EXIT_KINDS,
            len(set(texts)) == 1,
            residual,
            outputs["answer"].rules,
            outputs["answer"].changed,
        )

    def event_payload(
        self, exit_kind: ExitKind, redacted: Redacted, *, actor: str
    ) -> dict[str, object]:
        return {
            "exit": exit_kind,
            "actor": actor,
            "rules": list(redacted.rules),
            "hits": len(redacted.hits),
        }


# ---------------------------------------------------------------------------
# Refusal policy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Refusal:
    """A classified stop with a reason a person can act on."""

    kind: RefusalKind
    rule: str
    reason: str
    hint: str
    appeal: str

    def render(self) -> str:
        return "\n".join(
            (
                f"请求被拒绝（{self.kind}/{self.rule}）：{self.reason}",
                f"可做什么：{self.hint}",
                f"申请路径：{self.appeal}",
            )
        )

    def event_payload(
        self, *, surface: str, actor: str, tool: str = ""
    ) -> dict[str, object]:
        # The matched text is deliberately absent: writing it into the
        # log would put the credential or the injection payload in a
        # second, more widely readable place.
        return {
            "kind": self.kind,
            "rule": self.rule,
            "reason": self.reason,
            "appeal": self.appeal,
            "surface": surface,
            "tool": tool,
            "actor": actor,
        }


class RefusalPolicy:
    """A fixed table of verdicts on untrusted text."""

    def __init__(self, rules: Sequence[RefusalRule]) -> None:
        self._rules = tuple(rules)
        self._compiled = tuple(
            (rule, re.compile(rule.pattern, re.IGNORECASE)) for rule in rules
        )

    @property
    def rules(self) -> tuple[RefusalRule, ...]:
        return self._rules

    def classify(self, text: str) -> Refusal | None:
        for rule, pattern in self._compiled:
            if pattern.search(text):
                return Refusal(
                    rule.kind, rule.name, rule.reason, rule.hint, rule.appeal
                )
        return None

    def kinds(self) -> tuple[RefusalKind, ...]:
        return tuple(dict.fromkeys(rule.kind for rule in self._rules))


# ---------------------------------------------------------------------------
# Audit view
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuditRow:
    """One event as a five-tuple plus its location and outcome."""

    session_id: str
    seq: int
    who: str
    what: str
    when: str
    where: str
    why: str
    outcome: str
    kind: str

    def quintet(self) -> dict[str, str]:
        return {
            "who": self.who,
            "what": self.what,
            "when": self.when,
            "where": self.where,
            "why": self.why,
        }


_AUDIT_TABLE = "audit_quintet"
_AUDIT_DDL = f"""
CREATE OR REPLACE TEMP TABLE {_AUDIT_TABLE} (
    session_id VARCHAR,
    seq INTEGER,
    who VARCHAR,
    what VARCHAR,
    when_ts VARCHAR,
    where_ref VARCHAR,
    why VARCHAR,
    outcome VARCHAR,
    kind VARCHAR
)
"""

# Facts whose meaning is a decision are the ones an audit is asked about
# first. Ordinary conversation events still land in the table, but with
# an explicit `(none)` reason rather than an invented explanation.
_DECISION_KINDS = frozenset(
    {
        "principal_bound",
        "approval_requested",
        "approval_granted",
        "approval_denied",
        "approval_expired",
        "refusal_recorded",
        "redaction_applied",
        "policy_denied",
        "semantic_sql_rejected",
        "dry_plan_failed",
        "grounding_failed",
        "recovery_escalated",
        "session_finished",
    }
)

_REFUSAL_OUTCOMES = frozenset(
    {
        "approval_denied",
        "approval_expired",
        "refusal_recorded",
        "policy_denied",
        "semantic_sql_rejected",
        "dry_plan_failed",
        "grounding_failed",
    }
)


class AuditView:
    """A DuckDB projection of the append-only logs, never a second log.

    Every text column is passed through the audit exit before it is
    inserted. The source JSONL keeps the verbatim values because replay
    and investigation need them; the view is what a reader is allowed
    to see.

    This class is a local write sink (CREATE + INSERT on the service's
    own audit store), not a query-engine door: it never runs on a
    customer engine and stays outside the Connector protocol on purpose.
    """

    def __init__(self, conn: duckdb.DuckDBPyConnection, redaction: EnforcedRedaction):
        self._conn = conn
        self._redaction = redaction
        self._conn.execute(_AUDIT_DDL)

    @classmethod
    def from_events(
        cls,
        conn: duckdb.DuckDBPyConnection,
        events: Iterable[Event],
        redaction: EnforcedRedaction,
        *,
        session_id: str = "",
    ) -> AuditView:
        view = cls(conn, redaction)
        view.load(events, session_id=session_id)
        return view

    @classmethod
    def from_store(
        cls,
        conn: duckdb.DuckDBPyConnection,
        root: Path,
        redaction: EnforcedRedaction,
    ) -> AuditView:
        """Fold every session file under `root` into one table.

        A reader that wants the whole estate does not need a second
        export pipeline; the files are already append-only and complete.
        """
        view = cls(conn, redaction)
        for path in sorted(Path(root).glob("*.jsonl")):
            events = [
                Event.from_dict(json.loads(line))
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            view.load(events, session_id=path.stem)
        return view

    def load(self, events: Iterable[Event], *, session_id: str = "") -> None:
        actor = UNATTRIBUTED
        for event in events:
            if event.kind == "principal_bound":
                actor = str(event.payload.get("actor") or UNATTRIBUTED)
            row = self._row(event, session_id, actor)
            self._conn.execute(
                f"INSERT INTO {_AUDIT_TABLE} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    row.session_id,
                    row.seq,
                    row.who,
                    row.what,
                    row.when,
                    row.where,
                    row.why,
                    row.outcome,
                    row.kind,
                ],
            )

    def _row(self, event: Event, session_id: str, actor: str) -> AuditRow:
        payload = event.payload
        what = (
            payload.get("action")
            or payload.get("kind")
            or payload.get("name")
            or event.kind
        )
        where = (
            payload.get("tool")
            or payload.get("surface")
            or payload.get("model")
            or payload.get("exit")
            or session_id
        )
        why = payload.get("reason") or payload.get("rule") or NO_REASON
        ordinary = "decision" if event.kind in _DECISION_KINDS else "recorded"
        outcome = (
            "refused"
            if event.kind in _REFUSAL_OUTCOMES
            else str(payload.get("state") or payload.get("stopped") or ordinary)
        )
        return AuditRow(
            self._redaction.audit(session_id).text,
            event.seq,
            self._redaction.audit(actor).text,
            self._redaction.audit(str(what)).text,
            self._redaction.audit(event.ts).text,
            self._redaction.audit(f"{session_id}/{where}").text,
            self._redaction.audit(str(why)).text,
            self._redaction.audit(outcome).text,
            event.kind,
        )

    def rows(self) -> tuple[AuditRow, ...]:
        records = self._conn.execute(
            f"SELECT session_id, seq, who, what, when_ts, where_ref, why, "
            f"outcome, kind FROM {_AUDIT_TABLE} ORDER BY session_id, seq"
        ).fetchall()
        return tuple(
            AuditRow(
                str(r[0]),
                int(r[1]),
                str(r[2]),
                str(r[3]),
                str(r[4]),
                str(r[5]),
                str(r[6]),
                str(r[7]),
                str(r[8]),
            )
            for r in records
        )

    def sql(self, predicate: str = "") -> tuple[tuple[Any, ...], ...]:
        """A constrained read of the derived table.

        Only the WHERE clause is supplied by the caller and only one
        statement is allowed; the projection itself is fixed so a query
        cannot invent a column that the log does not have.
        """
        if ";" in predicate:
            raise ValueError("predicate must not contain a statement separator")
        clause = f"WHERE {predicate}" if predicate else ""
        records = self._conn.execute(
            f"SELECT who, what, when_ts, where_ref, why FROM {_AUDIT_TABLE} {clause}"
        ).fetchall()
        return tuple(tuple(r) for r in records)

    def counts_by_outcome(self) -> Mapping[str, int]:
        records = self._conn.execute(
            f"SELECT outcome, COUNT(*) FROM {_AUDIT_TABLE} GROUP BY outcome "
            "ORDER BY outcome"
        ).fetchall()
        return {str(name): int(count) for name, count in records}

    def quintet(self, session_id: str, seq: int) -> dict[str, str]:
        record = self._conn.execute(
            f"SELECT who, what, when_ts, where_ref, why FROM {_AUDIT_TABLE} "
            "WHERE session_id = ? AND seq = ?",
            [session_id, seq],
        ).fetchone()
        if record is None:
            raise KeyError(f"no audit row for {session_id}:{seq}")
        return dict(zip(QUINTET, (str(x) for x in record), strict=True))

    def gaps(self) -> tuple[tuple[str, int], ...]:
        """Rows with no actor or no reason — identity-chain holes."""
        records = self._conn.execute(
            f"SELECT session_id, seq FROM {_AUDIT_TABLE} "
            f"WHERE who = '{UNATTRIBUTED}' OR why = '{NO_REASON}' "
            "ORDER BY session_id, seq"
        ).fetchall()
        return tuple((str(r[0]), int(r[1])) for r in records)


__all__ = [
    "GOVERNANCE_SCHEMA_VERSION",
    "EXIT_KINDS",
    "QUINTET",
    "REFUSAL_KINDS",
    "UNATTRIBUTED",
    "ApprovalDecision",
    "ApprovalError",
    "ApprovalGate",
    "ApprovalGrant",
    "ApprovalRequired",
    "ApprovalRule",
    "ApprovalState",
    "ApprovalTicket",
    "AuditRow",
    "AuditView",
    "EnforcedRedaction",
    "GovernanceConfigError",
    "GovernancePolicy",
    "PrincipalBinding",
    "Redacted",
    "RedactionReport",
    "RedactionRule",
    "Refusal",
    "RefusalKind",
    "RefusalPolicy",
    "RefusalRule",
    "bind_principal",
    "call_fingerprint",
    "derive_approvals",
    "derive_principal",
    "last_ticket",
]
