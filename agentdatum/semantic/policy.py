"""Access control as a planning-time transformation.

ch20's permission check is a table allowlist applied to a finished SQL
statement. It answers "may this text run?", which is already too late for
a data agent: a post-execution filter can clean the answer, but the rows
have entered the model's context by then, and context exposure is the
leak. A restricted subject must instead be unable to *form* a query that
reads the restricted rows or columns.

The rules live in the manifest, not in code: they are data with addresses,
versioned and reviewed with the models they constrain (ch29). They are
evaluated once, between compile_intent and SQL generation, over a
LogicalPlan whose addresses are already bound. Three effects follow:
  - a table rule short-circuits with an explainable refusal;
  - a row rule becomes an ordinary Filter, so the generated SQL carries
    the predicate and no post-filter is needed;
  - a column rule removes or marks a Project column before any text
    exists. A masked column is refused when it feeds an aggregate or a
    predicate: masking a value that participates in a computation changes
    the computation's meaning, which is worse than a refusal.

Subject attributes enter rules as `@name` placeholders, resolved to SQL
literals here (WrenAI uses the same shape with SessionProperty). A missing
required attribute is a refusal, never a skipped rule: skipping a row
rule would silently widen the visible rows to the whole table.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from sqlglot import exp

from agentdatum.semantic.plan import ColumnRef, Filter, LogicalPlan

if TYPE_CHECKING:
    from agentdatum.semantic.model import Manifest

# ---------------------------------------------------------------------------
# Vocabularies
# ---------------------------------------------------------------------------

ColumnAction = Literal["deny", "mask"]
PolicyKind = Literal["table", "row", "column"]
DenialKind = Literal[
    "table_denied",
    "column_denied",
    "masked_computation",
    "unbound_predicate",
    "missing_subject_attribute",
    "missing_subject",
    "invalid_policy",
]

ANY_SUBJECT = "*"
MASK_VALUE = "***"
POLICY_SCHEMA_VERSION = 1

# An address in a bound expression or a column policy. Bare identifiers
# are never accepted: a rule without a model qualifier cannot be checked
# against the plan's path and would have to guess which table it limits.
_ADDRESS = re.compile(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b")
_ATTRIBUTE = re.compile(r"@([A-Za-z_]\w*)")

# The appeal half of a refusal is a fixed table, not model prose. A denial
# has to tell the user what to do next, and that text must be reviewable.
APPEALS: dict[DenialKind, str] = {
    "table_denied": "向数据管理员申请该表的主体授权；策略变更走同一条评审路径",
    "column_denied": "改用契约内可见的列，或申请该列的可见授权",
    "masked_computation": "改用不含该列的聚合口径，或申请明文授权；脱敏列不参与聚合",
    "unbound_predicate": "改问法使策略需要的模型进入连接路径，或申请调整策略的绑定地址",
    "missing_subject_attribute": "由会话鉴权补齐主体属性后重试；本实现以受信主体为前提",
    "missing_subject": "先绑定主体上下文再发起查询；主体为空时不放行任何编译路径",
    "invalid_policy": "请管理员修正 manifest 的 policies 段并重新通过装配期校验",
}

SUBJECT_HINT = (
    "这是权限拒绝，不是 SQL 错误：不要改写语句绕过策略。"
    "把拒绝原因与可申请路径转述给用户，或请用户改问法。"
)


class PolicyError(ValueError):
    """A malformed policy record, or one the assembly gate refused."""


class MissingSubject(Exception):
    """No trusted subject was bound at the session boundary."""


# ---------------------------------------------------------------------------
# The subject: who is asking
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Subject:
    """The identity a plan is compiled for. `name` selects the rules that
    apply; `attributes` supply the values their `@name` placeholders take.
    Both arrive from the session host, never from a tool argument: a value
    the model could set is not an identity, it is a prompt injection."""

    name: str
    attributes: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not self.name:
            raise PolicyError("subject name must not be empty")
        # A frozen dataclass with a plain dict is still mutable from the
        # inside. Copy to a read-only view so a rule can never see the
        # attributes change between matching and binding.
        object.__setattr__(self, "attributes", MappingProxyType(dict(self.attributes)))

    def value(self, attribute: str) -> str | None:
        return self.attributes.get(attribute)

    def to_dict(self) -> dict[str, object]:
        return {"name": self.name, "attributes": dict(self.attributes)}


class SubjectContext:
    """One trusted subject per run, bound at the session boundary.

    The registry and the Agent share this object: the tool face reads
    `current` at call time, so a subject bound by the host is visible to
    every tool without appearing in an input schema. Sub-sessions inherit
    the same context — a subagent must not be able to widen its parent's
    visibility by opening a new conversation.
    """

    def __init__(self) -> None:
        self._subject: Subject | None = None

    def bind(self, subject: Subject) -> None:
        self._subject = subject

    @property
    def current(self) -> Subject:
        if self._subject is None:
            raise MissingSubject("未绑定主体上下文，拒绝在匿名主体下编译任何查询")
        return self._subject

    @property
    def bound(self) -> bool:
        return self._subject is not None


# ---------------------------------------------------------------------------
# The three rule shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TablePolicy:
    """A model no subject in scope may read. Declaring the protected model
    in the manifest and refusing it here is stronger than leaving it out:
    the refusal can name the rule and the appeal path."""

    name: str
    subject: str
    model: str
    note: str = ""
    kind: Literal["table"] = "table"

    def __post_init__(self) -> None:
        if not all((self.name, self.subject, self.model)):
            raise PolicyError("table policy: name, subject and model must not be empty")

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "kind": self.kind,
            "subject": self.subject,
            "model": self.model,
            **({"note": self.note} if self.note else {}),
        }


@dataclass(frozen=True)
class RowPolicy:
    """One row predicate attached to a model. `predicate` is written in
    the same 模型.列 <比较符> 字面量 grammar as an intent filter, with
    `@name` in place of a subject attribute. Attributes are collected
    from the condition itself: a separate required-properties list could
    drift away from the expression that actually uses it."""

    name: str
    subject: str
    model: str
    predicate: str
    note: str = ""
    kind: Literal["row"] = "row"

    def __post_init__(self) -> None:
        if not all((self.name, self.subject, self.model, self.predicate.strip())):
            raise PolicyError("row policy: name, subject, model and predicate required")
        if not _ATTRIBUTE.search(self.predicate) and not _ADDRESS.search(
            self.predicate
        ):
            raise PolicyError(f"row policy {self.name!r}: predicate has no address")

    def attributes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(_ATTRIBUTE.findall(self.predicate)))

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "kind": self.kind,
            "subject": self.subject,
            "model": self.model,
            "predicate": self.predicate,
            **({"note": self.note} if self.note else {}),
        }


@dataclass(frozen=True)
class ColumnPolicy:
    """One column's visibility. `deny` refuses a plan that references the
    address at all; `mask` replaces the projected value with a constant
    and refuses the plan if that address feeds a computation."""

    name: str
    subject: str
    column: str
    action: ColumnAction
    note: str = ""
    kind: Literal["column"] = "column"

    def __post_init__(self) -> None:
        if not all((self.name, self.subject, self.column)):
            raise PolicyError("column policy: name, subject and column required")
        if self.action not in ("deny", "mask"):
            raise PolicyError(
                f"column policy {self.name!r}: unknown action {self.action!r}"
            )
        try:
            ColumnRef.parse(self.column)
        except ValueError as exc:
            raise PolicyError(f"column policy {self.name!r}: {exc}") from exc

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "kind": self.kind,
            "subject": self.subject,
            "column": self.column,
            "action": self.action,
            **({"note": self.note} if self.note else {}),
        }


Policy = TablePolicy | RowPolicy | ColumnPolicy

_POLICY_KEYS: dict[PolicyKind, frozenset[str]] = {
    "table": frozenset({"name", "kind", "subject", "model", "note"}),
    "row": frozenset({"name", "kind", "subject", "model", "predicate", "note"}),
    "column": frozenset({"name", "kind", "subject", "column", "action", "note"}),
}


def policy_from_dict(record: Mapping[str, object], path: str) -> Policy:
    """Strict YAML decode. An unknown key is refused rather than ignored:
    a silently dropped `subject` would turn a restricted rule into a
    global one, and a silently dropped `action` into a rule that does
    nothing."""
    kind = record.get("kind")
    if kind not in _POLICY_KEYS:
        raise PolicyError(f"{path}: unknown policy kind {kind!r}")
    unknown = set(record) - _POLICY_KEYS[kind]
    if unknown:
        raise PolicyError(f"{path}: unknown key(s) {sorted(unknown)}")
    required = {
        "table": ("name", "subject", "model"),
        "row": ("name", "subject", "model", "predicate"),
        "column": ("name", "subject", "column", "action"),
    }[kind]
    for key in required:
        if key not in record:
            raise PolicyError(f"{path}: missing required key {key!r}")
    values = {key: str(record[key]) for key in required}
    note = str(record.get("note", ""))
    if kind == "table":
        return TablePolicy(values["name"], values["subject"], values["model"], note)
    if kind == "row":
        return RowPolicy(
            values["name"],
            values["subject"],
            values["model"],
            values["predicate"],
            note,
        )
    action = values["action"]
    if action not in ("deny", "mask"):
        raise PolicyError(f"{path}: unknown column action {action!r}")
    return ColumnPolicy(
        values["name"], values["subject"], values["column"], action, note
    )


def matches(rule: Policy, subject: Subject) -> bool:
    return rule.subject == ANY_SUBJECT or rule.subject == subject.name


def validate_policies(manifest: Manifest) -> list[str]:
    """Assembly-time checks on the rule set. Shape errors already died in
    the constructors; here the rules face the two things outside them —
    the manifest they address and the filter grammar they will be bound
    into. A rule whose address does not exist, or whose predicate cannot
    be parsed, is a build failure, not a runtime surprise."""
    # Local import: compile.py imports model.py, which imports this module.
    from agentdatum.semantic.compile import parse_filter

    problems: list[str] = []
    seen: set[str] = set()
    for rule in manifest.policies:
        if rule.name in seen:
            problems.append(f"policy:{rule.name}: 规则名重复声明")
        seen.add(rule.name)
        if isinstance(rule, TablePolicy):
            if manifest.model(rule.model) is None:
                problems.append(
                    f"policy:{rule.name}.model: 模型 {rule.model!r} 不在契约里"
                )
        elif isinstance(rule, RowPolicy):
            if manifest.model(rule.model) is None:
                problems.append(
                    f"policy:{rule.name}.model: 模型 {rule.model!r} 不在契约里"
                )
            probe = _ATTRIBUTE.sub(
                lambda _: exp.Literal.string("__policy_probe__").sql(dialect="duckdb"),
                rule.predicate,
            )
            try:
                parse_filter(manifest, probe)
            except ValueError as exc:
                problems.append(f"policy:{rule.name}.predicate: {exc}")
        else:
            reference = ColumnRef.parse(rule.column)
            model = manifest.model(reference.model)
            if model is None or model.column(reference.column) is None:
                problems.append(
                    f"policy:{rule.name}.column: 地址 {rule.column} 不在契约里"
                )
    return problems


# ---------------------------------------------------------------------------
# Decisions are data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PolicyHit:
    """One rule that changed a plan. Kept as a value so the event log can
    say which rule produced a predicate or a masked column, and so a
    replay of the same manifest and subject reproduces the same plan."""

    name: str
    kind: PolicyKind
    target: str
    effect: str
    detail: str

    def render(self) -> str:
        return f"{self.kind}/{self.name} {self.target} -> {self.effect}: {self.detail}"

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "kind": self.kind,
            "target": self.target,
            "effect": self.effect,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class PolicyDenial:
    """An explainable refusal. Three fields carry the three things a user
    needs: what was blocked, which rule blocked it, and what to do next.
    The tool face turns this into a `rejected` result; the caller branches
    on `kind` and never parses the message."""

    kind: DenialKind
    name: str
    target: str
    subject: str
    reason: str
    appeal: str

    def render(self) -> str:
        return "\n".join(
            (
                f"[policy] {self.kind} 挡住了 {self.target}：{self.reason}",
                f"  依据：{self.name}（主体 {self.subject}）",
                f"  可申请路径：{self.appeal}",
            )
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "name": self.name,
            "target": self.target,
            "subject": self.subject,
            "reason": self.reason,
            "appeal": self.appeal,
        }


@dataclass(frozen=True)
class PolicyOutcome:
    """The result of compiling for one subject. `plan is None` whenever a
    denial exists: a refused request has no blueprint to generate from,
    which is what keeps the refusal short-circuited at the planning gate."""

    plan: LogicalPlan | None
    applied: tuple[PolicyHit, ...]
    denials: tuple[PolicyDenial, ...]
    subject: str

    @property
    def ok(self) -> bool:
        return not self.denials

    def render(self) -> str:
        lines = [f"[policy] subject={self.subject} applied={len(self.applied)}"]
        lines.extend(f"  {hit.render()}" for hit in self.applied)
        lines.extend(
            f"  denial: {denial.kind}/{denial.name}" for denial in self.denials
        )
        return "\n".join(lines)

    def event_payload(self) -> dict[str, object]:
        return {
            "subject": self.subject,
            "applied": [hit.to_dict() for hit in self.applied],
            "denials": [denial.to_dict() for denial in self.denials],
            "plan_signature": self.plan.signature() if self.plan is not None else None,
        }


def _denial(
    kind: DenialKind,
    name: str,
    target: str,
    subject: Subject,
    reason: str,
) -> PolicyDenial:
    return PolicyDenial(kind, name, target, subject.name, reason, APPEALS[kind])


# ---------------------------------------------------------------------------
# The transformation
# ---------------------------------------------------------------------------


def _models_of(plan: LogicalPlan) -> frozenset[str]:
    """Models a generated statement can actually address. `scan.model`
    may carry a self-join instance suffix (`orders#0`); the base name is
    what a rule and a manifest both speak."""
    names = {name.split("#", 1)[0] for name in plan.models}
    names.update(name.split("#", 1)[0] for name in plan.path())
    return frozenset(names)


def _addresses(plan: LogicalPlan) -> frozenset[str]:
    """Every bound address the plan reads, including the ones inside the
    expanded metric expression. A column rule has to see those too: a
    denied column reached through a calculated expression is still read."""
    found: set[str] = set()
    for column in plan.project.columns:
        found.update(f"{m}.{c}" for m, c in _ADDRESS.findall(column.source))
    found.update(f"{m}.{c}" for m, c in _ADDRESS.findall(plan.aggregate.expression))
    for ref in plan.aggregate.group_by:
        found.add(ref.render())
    for predicate in plan.filters:
        found.add(predicate.column.render())
    for join in plan.joins:
        for condition in join.conditions:
            found.add(condition.left.render())
            found.add(condition.right.render())
    return frozenset(found)


def _computes(plan: LogicalPlan, address: str, filters: Sequence[Filter]) -> bool:
    """True when the address feeds a fold or a predicate rather than just
    a projected label. A constant in the projection leaves the grouping
    intact; a constant inside AVG or WHERE changes what is computed."""
    computed = {f"{m}.{c}" for m, c in _ADDRESS.findall(plan.aggregate.expression)}
    if address in computed:
        return True
    return any(predicate.column.render() == address for predicate in filters)


def _bind(predicate: str, subject: Subject) -> tuple[str, tuple[str, ...]]:
    """Replace `@name` with a quoted SQL literal. Values never enter the
    statement as expressions: a subject attribute that parsed as SQL
    would be a way to smuggle a predicate into every plan of that user."""
    attributes = tuple(dict.fromkeys(_ATTRIBUTE.findall(predicate)))
    missing = tuple(name for name in attributes if subject.value(name) is None)

    def literal(match: re.Match[str]) -> str:
        value = subject.value(match.group(1))
        return exp.Literal.string(value if value is not None else "").sql(
            dialect="duckdb"
        )

    return _ATTRIBUTE.sub(literal, predicate), missing


def bind_policy_predicate(
    predicate: str, subject: Subject
) -> tuple[str, tuple[str, ...]]:
    """Public binding used by ch24's view builder. A policy predicate is
    bound to the same trusted subject whichever lane consumes it; keeping
    one binder prevents the two lanes from disagreeing about what a
    `@name` placeholder means."""
    return _bind(predicate, subject)


def apply_policy(
    plan: LogicalPlan, subject: Subject, manifest: Manifest
) -> PolicyOutcome:
    """Compile a plan for one subject. Three passes over the same rule
    set: table rules short-circuit, column rules prune or mark the
    projection, row rules append Filters. Every change is recorded as a
    hit; every condition the planner cannot satisfy becomes a denial.

    The input plan is frozen and never mutated. A denied request returns
    `plan=None`, so no caller can accidentally generate SQL from a plan
    that failed its policy gate."""
    # Local import for the same cycle as validate_policies.
    from agentdatum.semantic.compile import parse_filter

    models = _models_of(plan)
    applied: list[PolicyHit] = []
    denials: list[PolicyDenial] = []

    for rule in manifest.policies:
        if isinstance(rule, TablePolicy) and matches(rule, subject):
            if rule.model in models:
                denials.append(
                    _denial(
                        "table_denied",
                        rule.name,
                        rule.model,
                        subject,
                        f"计划读取了受限模型 {rule.model!r}",
                    )
                )
    if denials:
        return PolicyOutcome(None, (), tuple(denials), subject.name)

    filters = list(plan.filters)
    columns = list(plan.project.columns)
    for rule in manifest.policies:
        if not matches(rule, subject) or not isinstance(rule, RowPolicy):
            continue
        if rule.model not in models:
            continue
        bound, missing = _bind(rule.predicate, subject)
        if missing:
            denials.append(
                _denial(
                    "missing_subject_attribute",
                    rule.name,
                    ",".join(missing),
                    subject,
                    "策略所需的主体属性缺失；跳过该规则等于放行全表",
                )
            )
            continue
        try:
            predicate = parse_filter(manifest, bound)
        except ValueError as exc:
            denials.append(
                _denial(
                    "invalid_policy",
                    rule.name,
                    rule.predicate,
                    subject,
                    f"策略谓词无法编译：{exc}",
                )
            )
            continue
        if predicate.column.model not in models:
            denials.append(
                _denial(
                    "unbound_predicate",
                    rule.name,
                    predicate.column.render(),
                    subject,
                    f"策略模型 {rule.model} 在计划里，但谓词列所属模型 "
                    f"{predicate.column.model} 不在连接路径上",
                )
            )
            continue
        filters.append(predicate)
        applied.append(
            PolicyHit(rule.name, "row", rule.model, "predicate", predicate.render())
        )

    # Column rules run after row injection: a predicate a row rule just
    # added is a read too, and a denied or masked column must not slip in
    # through a policy's own WHERE clause.
    addresses = _addresses(replace(plan, filters=tuple(filters)))
    for rule in manifest.policies:
        if not matches(rule, subject) or not isinstance(rule, ColumnPolicy):
            continue
        if rule.column not in addresses:
            continue
        if rule.action == "deny":
            denials.append(
                _denial(
                    "column_denied",
                    rule.name,
                    rule.column,
                    subject,
                    f"计划引用了不可见列 {rule.column}",
                )
            )
            continue
        if _computes(plan, rule.column, filters):
            denials.append(
                _denial(
                    "masked_computation",
                    rule.name,
                    rule.column,
                    subject,
                    f"脱敏列 {rule.column} 参与聚合或过滤，替换会改变计算语义",
                )
            )
            continue
        marked = 0
        for index, column in enumerate(columns):
            if column.role == "dimension" and column.source == rule.column:
                columns[index] = replace(column, masked=True)
                marked += 1
        if marked:
            applied.append(
                PolicyHit(
                    rule.name,
                    "column",
                    rule.column,
                    "mask",
                    f"{marked} 个投影列标记为 {MASK_VALUE}",
                )
            )

    if denials:
        return PolicyOutcome(None, (), tuple(denials), subject.name)
    revised = replace(
        plan,
        filters=tuple(filters),
        project=replace(plan.project, columns=tuple(columns)),
    )
    return PolicyOutcome(revised, tuple(applied), (), subject.name)


def denial_for_subject(subject: Subject | None) -> PolicyDenial:
    """The fail-closed refusal used when the tool face cannot name a
    trusted subject. Anonymous compilation is not a weaker permission;
    it is no permission at all."""
    return PolicyDenial(
        "missing_subject",
        "subject_binding",
        "session",
        subject.name if subject else "(anonymous)",
        "会话未绑定受信主体，策略无法判定",
        APPEALS["missing_subject"],
    )


def visible_policies(
    policies: Sequence[Policy], subject: Subject
) -> tuple[Policy, ...]:
    """The rules a subject is subject to. Useful for the tool face and
    for tests: the same selector drives both, so a demo cannot display a
    rule the compiler would ignore."""
    return tuple(rule for rule in policies if matches(rule, subject))


__all__ = [
    "ANY_SUBJECT",
    "APPEALS",
    "ColumnAction",
    "ColumnPolicy",
    "DenialKind",
    "MASK_VALUE",
    "MissingSubject",
    "POLICY_SCHEMA_VERSION",
    "Policy",
    "PolicyDenial",
    "PolicyError",
    "PolicyHit",
    "PolicyKind",
    "PolicyOutcome",
    "RowPolicy",
    "SUBJECT_HINT",
    "Subject",
    "SubjectContext",
    "TablePolicy",
    "apply_policy",
    "bind_policy_predicate",
    "denial_for_subject",
    "matches",
    "policy_from_dict",
    "validate_policies",
    "visible_policies",
]
