"""Policy-derived safe views: the semantic SQL lane's only data door.

ch22 rewrote a LogicalPlan before SQL existed. That works while the plan
carries every address a rule needs, and stops working the moment a query
is written as SQL instead of assembled from an intent. ch24 keeps the
same rules but moves the transformation one step earlier: each contract
model is registered in DataFusion as a view whose projection and WHERE
clause are built from the subject's policies. A restricted subject cannot
form a statement that reads a denied table or column, because those names
never enter the catalog — the binder refuses them, not a post-hoc check.

The physical table is aliased to the contract model name inside the view.
That one choice lets a calculated column's expansion (`orders.amt / 100`)
be reused verbatim by both lanes instead of being rewritten for a second
namespace. Physical tables are deregistered after the views are built;
DataFusion's view keeps its resolved plan, so removing the source does not
remove the view, but it does remove every way a model-written statement
could address the source directly.

Nothing here executes a query. A ViewSet is data: it can be rendered,
logged and compared before a session is assembled.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from sqlglot import exp

from agentdatum.semantic import sql as sqlfront
from agentdatum.semantic.compile import (
    expand_calculated_column,
    parse_filter,
)
from agentdatum.semantic.graph import PathFound, RelationshipGraph
from agentdatum.semantic.model import Column, Manifest
from agentdatum.semantic.plan import ColumnRef, Filter
from agentdatum.semantic.policy import (
    APPEALS,
    MASK_VALUE,
    ColumnPolicy,
    DenialKind,
    PolicyDenial,
    RowPolicy,
    Subject,
    TablePolicy,
    bind_policy_predicate,
    matches,
)

ViewErrorKind = Literal["invalid_view", "unbound_predicate", "invalid_policy"]

PHYSICAL_PREFIX = "__physical_"
# DataFusion 默认不对标识符做大小写归一化（裸写 CDSCode 被当成 cdscode），
# DuckDB 会归一化成小写。只有全小写+下划线的名字才可能被两个引擎
# 一致处理——其余一律 quoted，消除歧义。
_SAFE_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")

# 保留字即使全小写也不能裸写。BIRD 的 financial 库就有模型叫 `order`，
# 视图里 `AS order` 会被 DataFusion 当成 ORDER BY 的关键字而解析失败。
# 与大小写规则合并到同一个判定，保证 DDL、视图、导出三处口径一致。
_SQL_RESERVED = frozenset(
    {
        "all",
        "alter",
        "and",
        "any",
        "as",
        "asc",
        "between",
        "by",
        "case",
        "cast",
        "check",
        "collate",
        "column",
        "commit",
        "constraint",
        "create",
        "cross",
        "current",
        "database",
        "default",
        "delete",
        "desc",
        "distinct",
        "drop",
        "else",
        "end",
        "escape",
        "except",
        "exists",
        "extract",
        "false",
        "following",
        "foreign",
        "from",
        "full",
        "function",
        "grant",
        "group",
        "having",
        "if",
        "in",
        "index",
        "inner",
        "insert",
        "intersect",
        "into",
        "is",
        "join",
        "key",
        "language",
        "lateral",
        "leading",
        "left",
        "like",
        "limit",
        "natural",
        "not",
        "null",
        "offset",
        "on",
        "only",
        "or",
        "order",
        "outer",
        "over",
        "partition",
        "preceding",
        "primary",
        "procedure",
        "range",
        "references",
        "return",
        "returns",
        "right",
        "rollback",
        "row",
        "rows",
        "schema",
        "select",
        "sequence",
        "table",
        "then",
        "trailing",
        "transaction",
        "trigger",
        "true",
        "trim",
        "union",
        "unique",
        "update",
        "using",
        "values",
        "view",
        "when",
        "where",
        "window",
        "with",
    }
)


def sql_identifier(name: str) -> exp.Identifier:
    """One quoting rule for every SQL surface the contract touches.

    A name is safe to write bare only when it is lowercase/underscore and
    not a reserved word. Mixed case (`Examination`, `__physical_Laboratory`)
    and keywords (`order`) get quoted so DDL registration, view binding
    and backend export all spell the same identifier."""
    safe = bool(_SAFE_IDENT.match(name)) and name not in _SQL_RESERVED
    return exp.to_identifier(name, quoted=not safe)


class ViewBuildError(ValueError):
    """A view definition that cannot be built honestly. Callers branch on
    `kind`; a malformed rule is a refusal, never a view with a missing
    predicate."""

    def __init__(self, kind: ViewErrorKind, message: str, hint: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint


@dataclass(frozen=True)
class SafeView:
    """One registered view and the facts an auditor needs about it.
    `sql` is the definition handed to DataFusion; `columns` is the set a
    binder will accept; `predicates` and `rules` name the policy effects
    that shaped it."""

    name: str
    model: str
    table_reference: str
    sql: str
    columns: tuple[str, ...]
    masked: tuple[str, ...]
    denied: tuple[str, ...]
    predicates: tuple[str, ...]
    rules: tuple[str, ...]

    def render(self) -> str:
        effects = ", ".join(self.predicates) or "(no row rule)"
        return (
            f"{self.name} <- {self.table_reference} "
            f"columns={len(self.columns)} masked={','.join(self.masked) or '-'} "
            f"denied={','.join(self.denied) or '-'} [{effects}]"
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "model": self.model,
            "table_reference": self.table_reference,
            "sql": self.sql,
            "columns": list(self.columns),
            "masked": list(self.masked),
            "denied": list(self.denied),
            "predicates": list(self.predicates),
            "rules": list(self.rules),
        }


@dataclass(frozen=True)
class BlockedModel:
    """A model with no view, and the rule that kept it out. A table rule
    is not an assembly-time refusal: lane A refuses it only when a plan
    reads it, so the SQL lane must refuse it only when a statement names
    it. Keeping the rule here makes that refusal attributable."""

    model: str
    rule: str


@dataclass(frozen=True)
class ViewSet:
    """Every view a subject may address. `denials` is empty only when all
    applicable rules were bound; a ViewSet with a denial registers no
    views at all, because a partially built catalog would be a catalog
    with an unknown hole in it."""

    subject: str
    views: tuple[SafeView, ...] = ()
    blocked: tuple[BlockedModel, ...] = ()
    denials: tuple[PolicyDenial, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.denials

    @property
    def names(self) -> frozenset[str]:
        return frozenset(view.name for view in self.views)

    def view(self, name: str) -> SafeView | None:
        for view in self.views:
            if view.name == name:
                return view
        return None

    def blocked_rule(self, model: str) -> str | None:
        for item in self.blocked:
            if item.model == model:
                return item.rule
        return None

    def denied_columns(self) -> frozenset[str]:
        return frozenset(
            f"{view.model}.{name}" for view in self.views for name in view.denied
        )

    def masked_columns(self) -> frozenset[str]:
        return frozenset(
            f"{view.model}.{name}" for view in self.views for name in view.masked
        )

    def render(self) -> str:
        lines = [f"[views] subject={self.subject} registered={len(self.views)}"]
        lines.extend(f"  {view.render()}" for view in self.views)
        lines.extend(f"  blocked: {item.model} by {item.rule}" for item in self.blocked)
        lines.extend(
            f"  denial: {denial.kind}/{denial.name}" for denial in self.denials
        )
        return "\n".join(lines)

    def event_payload(self) -> dict[str, object]:
        return {
            "subject": self.subject,
            "views": [view.to_dict() for view in self.views],
            "blocked": [
                {"model": item.model, "rule": item.rule} for item in self.blocked
            ],
            "denials": [denial.to_dict() for denial in self.denials],
        }


def _identifier(name: str) -> exp.Identifier:
    return sql_identifier(name)


def _column(ref: ColumnRef) -> exp.Column:
    return exp.column(sql_identifier(ref.column), table=sql_identifier(ref.model))


def physical_name(model: str) -> str:
    """The temporary registration name. It is never a contract model, so
    a statement that names it can be told apart from one that names a
    semantic object without guessing from the shape of the identifier."""
    return f"{PHYSICAL_PREFIX}{model}"


def _table_source(model: str) -> exp.Table:
    return exp.alias_(
        exp.Table(this=sql_identifier(physical_name(model))),
        sql_identifier(model),
        table=True,
    )


def _denial(
    kind: DenialKind, name: str, target: str, subject: Subject, reason: str
) -> PolicyDenial:
    return PolicyDenial(kind, name, target, subject.name, reason, APPEALS[kind])


def _filter_node(predicate: Filter) -> exp.Expression:
    """A bound policy predicate as an AST node. Literals were gated by
    `parse_filter`, so parsing them here yields a node, never an injected
    fragment."""
    column = _column(predicate.column)
    operator = predicate.operator.lower()
    if operator == "is null":
        return exp.Is(this=column, expression=exp.Null())
    if operator == "is not null":
        return exp.Not(this=exp.Is(this=column, expression=exp.Null()))
    try:
        value = sqlfront.parse(predicate.value)
    except sqlfront.SqlglotError as exc:
        raise ViewBuildError(
            "invalid_policy",
            f"策略谓词值 {predicate.value!r} 无法解析：{exc.message}",
            "改用契约允许的数字、字符串或日期字面量",
        ) from exc
    nodes: dict[str, type[exp.Binary]] = {
        "=": exp.EQ,
        "!=": exp.NEQ,
        "<": exp.LT,
        "<=": exp.LTE,
        ">": exp.GT,
        ">=": exp.GTE,
        "like": exp.Like,
    }
    node = nodes.get(operator)
    if node is None:
        raise ViewBuildError(
            "invalid_policy",
            f"策略运算符 {operator!r} 没有对应的 SQL 节点",
            "改用契约允许的比较运算符",
        )
    return node(this=column, expression=value)


def _and_all(nodes: list[exp.Expression]) -> exp.Expression:
    result = nodes[0]
    for node in nodes[1:]:
        result = exp.And(this=result, expression=node)
    return result


def _exists_node(
    graph: RelationshipGraph,
    source_model: str,
    predicate: Filter,
    rule: RowPolicy,
) -> exp.Expression:
    """A row rule whose address lives on another model. The declared
    relationship supplies the join keys; a path longer than one hop, an
    ambiguous path or no path is a refusal, because silently skipping the
    rule would widen the visible rows to the whole table."""
    target = predicate.column.model
    result = graph.find_path(source_model, target)
    if not isinstance(result, PathFound) or len(result.steps) != 1:
        raise ViewBuildError(
            "unbound_predicate",
            f"规则 {rule.name} 的谓词列在 {target}，从 {source_model} "
            "没有唯一的单跳连接路径",
            "在契约里补一条直连关系，或把谓词改写到本模型的列",
        )
    step = result.steps[0]
    conditions: list[exp.Expression] = [
        exp.EQ(this=_column(condition.left), expression=_column(condition.right))
        for condition in step.conditions
    ]
    conditions.append(_filter_node(predicate))
    subquery = (
        exp.select(exp.Literal.number(1))
        .from_(_table_source(target))
        .where(_and_all(conditions))
    )
    return exp.Exists(this=subquery)


def _projection(manifest: Manifest, model_name: str, column: Column) -> exp.Expression:
    """One view column. A calculated column is expanded in place so the
    view exposes the contract's meaning, not the physical storage."""
    if column.expression is None:
        return exp.alias_(
            _column(ColumnRef(model_name, column.name)),
            _identifier(column.name),
        )
    expanded = expand_calculated_column(manifest, model_name, column.expression)
    return exp.alias_(sqlfront.parse(expanded), _identifier(column.name))


def _dependencies(expression: str) -> frozenset[str]:
    """Addresses a calculated column reads. A denied column reached
    through a calculation is still read, so that calculation cannot stay
    in the view's projection."""
    return frozenset(sqlfront.column_refs(sqlfront.parse(expression)))


def build_views(
    manifest: Manifest,
    subject: Subject,
    *,
    graph: RelationshipGraph | None = None,
) -> ViewSet:
    """Compile the manifest's rule set for one subject into view
    definitions. Table rules remove the view, column rules shape its
    projection, row rules become predicates or EXISTS subqueries. Every
    rule that cannot be satisfied becomes a denial and the whole catalog
    is withheld — a fail-closed session is better than a partial one."""
    solver = graph or RelationshipGraph(manifest)
    applicable = tuple(rule for rule in manifest.policies if matches(rule, subject))
    blocked = tuple(
        BlockedModel(rule.model, rule.name)
        for rule in applicable
        if isinstance(rule, TablePolicy)
    )
    denied_models = frozenset(item.model for item in blocked)
    denials: list[PolicyDenial] = []
    views: list[SafeView] = []
    for model in manifest.models:
        if model.name in denied_models:
            continue
        column_rules = tuple(
            item for item in applicable if isinstance(item, ColumnPolicy)
        )
        denied: list[str] = []
        masked: list[str] = []
        for rule in column_rules:
            address = ColumnRef.parse(rule.column)
            if address.model != model.name:
                continue
            if rule.action == "deny":
                denied.append(address.column)
            elif address.column not in masked:
                masked.append(address.column)
        denied_set = frozenset(f"{model.name}.{name}" for name in denied)

        projections: list[exp.Expression] = []
        for column in model.columns:
            if column.name in denied:
                continue
            if column.expression is not None:
                expanded = expand_calculated_column(
                    manifest, model.name, column.expression
                )
                if _dependencies(expanded) & denied_set:
                    denied.append(column.name)
                    continue
            if column.name in masked:
                projections.append(
                    exp.alias_(exp.Literal.string(MASK_VALUE), _identifier(column.name))
                )
            else:
                projections.append(_projection(manifest, model.name, column))
        if not projections:
            raise ViewBuildError(
                "invalid_view",
                f"模型 {model.name} 的所有列都被策略排除，视图没有可投影的列",
                "放宽列规则，或为该主体改用别的契约模型",
            )

        conditions: list[exp.Expression] = []
        predicates: list[str] = []
        rules: list[str] = []
        for rule in applicable:
            if not isinstance(rule, RowPolicy) or rule.model != model.name:
                continue
            bound, missing = bind_policy_predicate(rule.predicate, subject)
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
                if predicate.column.model == model.name:
                    node = _filter_node(predicate)
                else:
                    node = _exists_node(solver, model.name, predicate, rule)
            except (ValueError, ViewBuildError) as exc:
                reason = exc.message if isinstance(exc, ViewBuildError) else str(exc)
                denials.append(
                    _denial(
                        "invalid_policy",
                        rule.name,
                        rule.predicate,
                        subject,
                        f"策略谓词无法编译进视图：{reason}",
                    )
                )
                continue
            conditions.append(node)
            predicates.append(f"{rule.name}:{predicate.render()}")
            rules.append(rule.name)

        statement = exp.select(*projections).from_(_table_source(model.name))
        if conditions:
            statement = statement.where(_and_all(conditions))
        views.append(
            SafeView(
                name=model.name,
                model=model.name,
                table_reference=model.table_reference,
                sql=statement.sql(),
                columns=tuple(projection.alias_or_name for projection in projections),
                masked=tuple(masked),
                denied=tuple(denied),
                predicates=tuple(predicates),
                rules=tuple(dict.fromkeys(rules)),
            )
        )

    if denials:
        return ViewSet(subject.name, (), blocked, tuple(denials))
    return ViewSet(subject.name, tuple(views), blocked)


__all__ = [
    "PHYSICAL_PREFIX",
    "BlockedModel",
    "SafeView",
    "ViewBuildError",
    "ViewErrorKind",
    "ViewSet",
    "build_views",
    "physical_name",
]
