"""The logical plan: what a query means, before any dialect says it.

ch17 fixed the calibers in a manifest; this module is the shape a
question takes once those calibers have been consumed. Five operators —
Scan, Join, Aggregate, Filter, Project — describe the query without
committing to a table alias, a SQL spelling, or an engine. That
separation is the whole point: a plan can be checked, compared and
printed before it can be run, and the same plan can later be turned into
text for more than one database.

Every node is frozen and every field is a value, not a callback. Two
compilations of the same intent therefore compare equal and hash the
same; determinism is a property of the data shape, not a promise the
caller has to keep. The `kind` literal on each node is the same
discriminated-union discipline the wire messages use (ch05).

Nothing here emits SQL. A plan is a blueprint: its last word is Project,
and turning that blueprint into an executable statement is a separate
concern with its own contract.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Aggregation = Literal["sum", "count", "count_distinct", "avg", "min", "max", "none"]
Direction = Literal["forward", "reverse"]


class PlanError(ValueError):
    """A plan shape that cannot be rendered or compared honestly."""


@dataclass(frozen=True)
class ColumnRef:
    """A bound address inside the contract: `model.column`, never a bare
    physical name. Binding happens at compile time, so a plan cannot
    carry a reference the manifest never declared."""

    model: str
    column: str

    @classmethod
    def parse(cls, text: str) -> ColumnRef:
        parts = text.split(".")
        if len(parts) != 2 or not all(part.strip() for part in parts):
            raise PlanError(f"列引用 {text!r} 必须是 模型.列 形式")
        return cls(parts[0].strip(), parts[1].strip())

    def render(self) -> str:
        return f"{self.model}.{self.column}"


@dataclass(frozen=True)
class JoinCondition:
    """One equality between two bound columns. Cardinality lives on the
    join, not here: a condition says which keys match, the relationship
    says what that match does to the row count."""

    left: ColumnRef
    right: ColumnRef

    def render(self) -> str:
        return f"{self.left.render()} = {self.right.render()}"


@dataclass(frozen=True)
class Scan:
    """One model read once. `table` is the physical address from
    table_reference; the model name stays the identity everything else
    in the plan speaks."""

    model: str
    table: str
    kind: Literal["scan"] = "scan"


@dataclass(frozen=True)
class Join:
    """One hop on a solved path. `direction=reverse` means the path
    walked a declared relationship against its left-to-right arrow, so
    the key pair is flipped but the equality is unchanged. `fanout`
    records whether this hop can multiply the rows of the model it
    starts from — the fact the aggregate ordering depends on."""

    relationship: str
    left: str
    right: str
    conditions: tuple[JoinCondition, ...]
    cardinality: str
    direction: Direction
    fanout: bool
    kind: Literal["join"] = "join"

    def render(self) -> str:
        keys = " AND ".join(c.render() for c in self.conditions)
        return (
            f"{self.relationship} {self.left}->{self.right} "
            f"({self.direction}/{self.cardinality}"
            f"{'/fanout' if self.fanout else ''}) ON {keys}"
        )


@dataclass(frozen=True)
class Aggregate:
    """The fold over rows. `expression` is the fully bound metric
    caliber (calculated columns already expanded), `group_by` are the
    legal dimensions, and `source_model` is the grain the fold happens
    at. `pre_aggregate` is the fan-out guard: when a one-to-many hop
    sits between this grain and a dimension, the fold must happen
    before the join, not after it."""

    function: Aggregation
    expression: str
    output: str
    group_by: tuple[ColumnRef, ...]
    source_model: str
    pre_aggregate: bool
    kind: Literal["aggregate"] = "aggregate"

    def render(self) -> str:
        groups = ", ".join(c.render() for c in self.group_by) or "(no group)"
        head = f"{self.function}({self.expression}) AS {self.output}"
        return f"{head} GROUP BY {groups} @ {self.source_model}"


@dataclass(frozen=True)
class Filter:
    """One row predicate. `value` is a literal already checked against a
    small allowlist; no raw SQL fragment ever enters a plan."""

    column: ColumnRef
    operator: str
    value: str
    # Enum columns arrive with mixed casing. The predicate parser accepts
    # `lower(模型.列) = '值'` as one citable shape instead of teaching the
    # model a spelling it then refuses to parse.
    wrap: Literal["", "lower"] = ""
    kind: Literal["filter"] = "filter"

    def render(self) -> str:
        column = self.column.render()
        if self.wrap:
            column = f"{self.wrap}({column})"
        if self.operator in ("is null", "is not null"):
            return f"{column} {self.operator}"
        return f"{column} {self.operator} {self.value}"


@dataclass(frozen=True)
class ProjectColumn:
    """One output column and the role it plays. Keeping the role with
    the column lets a later checker tell a dimension from a measure
    without re-parsing the expression. `masked` is set by ch23's policy
    pass: the column still defines the grouping, but its label is
    replaced by a constant in the generated projection."""

    name: str
    source: str
    role: Literal["dimension", "measure"]
    masked: bool = False


@dataclass(frozen=True)
class Project:
    """The public shape of the answer: which columns, in what order,
    with what ordering and cap. A plan ends here; there is no node
    after it."""

    columns: tuple[ProjectColumn, ...]
    order_by: tuple[str, ...] = ()
    limit: int | None = None
    kind: Literal["project"] = "project"

    def render(self) -> str:
        cols = ", ".join(
            f"{c.name}[masked]" if c.masked else c.name for c in self.columns
        )
        tail = ""
        if self.order_by:
            tail += " ORDER BY " + ", ".join(self.order_by)
        if self.limit is not None:
            tail += f" LIMIT {self.limit}"
        return f"SELECT {cols}{tail}"


@dataclass(frozen=True)
class LogicalPlan:
    """One query as a linear join tree plus one aggregate. `models` is
    the full set of models the intent touched, `path()` the order the
    solver connected them, and `fanout_safe` says whether any hop on
    that path could have inflated an aggregate taken after it.

    The linear shape is a deliberate limit, not an oversight: a metric
    whose expression contains two aggregates over different models
    needs two folds joined by a projection, and that is outside this
    chapter's operator set (compile.py refuses it by name)."""

    metric: str
    scan: Scan
    joins: tuple[Join, ...]
    aggregate: Aggregate
    filters: tuple[Filter, ...]
    project: Project
    models: tuple[str, ...]
    fanout_safe: bool
    kind: Literal["logical_plan"] = "logical_plan"

    def path(self) -> tuple[str, ...]:
        """Root first, then every model the joins introduce."""
        order = [self.scan.model]
        for join in self.joins:
            if join.right not in order:
                order.append(join.right)
            if join.left not in order:
                order.append(join.left)
        return tuple(order)

    def signature(self) -> str:
        """A stable one-line summary: the same intent always yields the
        same bytes, which is what the F2 comparison checks."""
        hops = ">".join(j.relationship for j in self.joins) or "(scan only)"
        groups = ",".join(c.render() for c in self.aggregate.group_by) or "-"
        preds = ";".join(f.render() for f in self.filters) or "-"
        return (
            f"metric={self.metric} path={'->'.join(self.path())} hops={hops} "
            f"agg={self.aggregate.function} group={groups} filter={preds}"
        )

    def to_dict(self) -> dict:
        """Plain data for a log or a test. Deliberately not JSON Schema:
        this is a bookkeeping form, while the intent's input contract is
        the checked one (ch07)."""
        return {
            "metric": self.metric,
            "models": list(self.models),
            "scan": {"model": self.scan.model, "table": self.scan.table},
            "joins": [
                {
                    "relationship": j.relationship,
                    "left": j.left,
                    "right": j.right,
                    "conditions": [c.render() for c in j.conditions],
                    "cardinality": j.cardinality,
                    "direction": j.direction,
                    "fanout": j.fanout,
                }
                for j in self.joins
            ],
            "aggregate": {
                "function": self.aggregate.function,
                "expression": self.aggregate.expression,
                "output": self.aggregate.output,
                "group_by": [c.render() for c in self.aggregate.group_by],
                "source_model": self.aggregate.source_model,
                "pre_aggregate": self.aggregate.pre_aggregate,
            },
            "filters": [f.render() for f in self.filters],
            "project": {
                "columns": [
                    {
                        "name": c.name,
                        "source": c.source,
                        "role": c.role,
                        "masked": c.masked,
                    }
                    for c in self.project.columns
                ],
                "order_by": list(self.project.order_by),
                "limit": self.project.limit,
            },
            "fanout_safe": self.fanout_safe,
        }


def render_plan(plan: LogicalPlan) -> str:
    """A readable tree. The demo prints this verbatim, and the book
    explains it line by line; it is also the form a human reviews before
    any dialect gets involved."""

    lines = [f"LogicalPlan metric={plan.metric} models={','.join(plan.models)}"]
    lines.append(f"  Scan      {plan.scan.model} -> {plan.scan.table}")
    for join in plan.joins:
        lines.append(f"  Join      {join.render()}")
    for predicate in plan.filters:
        lines.append(f"  Filter    {predicate.render()}")
    lines.append(f"  Aggregate {plan.aggregate.render()}")
    lines.append(f"  Project   {plan.project.render()}")
    lines.append(
        f"  Guard     fanout_safe={plan.fanout_safe} "
        f"pre_aggregate={plan.aggregate.pre_aggregate}"
    )
    return "\n".join(lines)


__all__ = [
    "Aggregate",
    "Aggregation",
    "ColumnRef",
    "Direction",
    "Filter",
    "Join",
    "JoinCondition",
    "LogicalPlan",
    "PlanError",
    "Project",
    "ProjectColumn",
    "Scan",
    "render_plan",
]
