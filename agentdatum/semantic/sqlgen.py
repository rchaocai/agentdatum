"""The plan-to-SQL exit: one canonical spelling, dialects at the edge.

ch18 ends at a LogicalPlan, a blueprint with no dialect and no result.
This module turns that blueprint into a SQL AST and renders it once in a
canonical dialect. The AST is the product, not a string assembled from
fragments: identifiers, quoting, parentheses, the aggregate/group binding
and the join conditions are all structural facts, so a generated statement
cannot be malformed by a spelling mistake in a template.

No optimizer rule runs here. sqlglot's rewriting rules expand every table
into a derived subquery and push predicates below a `WHERE TRUE`, which
breaks the round-trip a later checker needs. Rule and cost-based decisions
belong to the engine that executes the statement.

A plan whose fan-out guard asks for aggregation before join is refused by
name: implementing that ordering needs an optimizer, and silently emitting
a post-join aggregate would inflate the numbers the contract exists to
protect.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from sqlglot import exp

from agentdatum.semantic import sql as sqlfront
from agentdatum.semantic.model import Manifest
from agentdatum.semantic.plan import (
    ColumnRef,
    Filter,
    LogicalPlan,
)
from agentdatum.semantic.policy import MASK_VALUE

Dialect = Literal["duckdb", "postgres", "bigquery", "sqlite", "clickhouse"]
SUPPORTED_DIALECTS: tuple[str, ...] = (
    "duckdb",
    "postgres",
    "bigquery",
    "sqlite",
    "clickhouse",
)

_SAFE_IDENT = re.compile(r"^[A-Za-z_]\w*$")
_AGGREGATIONS: dict[str, type[exp.Func]] = {
    "sum": exp.Sum,
    "avg": exp.Avg,
    "min": exp.Min,
    "max": exp.Max,
    "count": exp.Count,
}


class SqlgenError(Exception):
    """A classified refusal from the generator. Callers branch on `kind`;
    parsing the message would couple them to wording."""

    def __init__(self, kind: str, message: str, hint: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint


@dataclass(frozen=True)
class GeneratedSQL:
    """One output and the facts needed to audit it. `canonical` is the
    single dialect the generator speaks; `sql` is what a target engine
    receives; `plan_signature` ties both back to the blueprint."""

    canonical: str
    sql: str
    dialect: str
    plan_signature: str

    @property
    def transpiled(self) -> bool:
        return self.dialect != sqlfront.DEFAULT_DIALECT

    def to_dict(self) -> dict:
        return {
            "canonical": self.canonical,
            "sql": self.sql,
            "dialect": self.dialect,
            "plan_signature": self.plan_signature,
            "transpiled": self.transpiled,
        }


def _identifier(name: str) -> exp.Identifier:
    """Quoting is a structural decision, not a formatting choice: a metric
    name in Chinese or a dimension address with a dot would otherwise be
    read as an operator or an unquoted identifier."""
    return exp.to_identifier(name, quoted=not bool(_SAFE_IDENT.match(name)))


def _column(ref: ColumnRef) -> exp.Column:
    return exp.column(_identifier(ref.column), table=_identifier(ref.model))


def _physical_table(manifest: Manifest, alias: str) -> str:
    """A self-join instance such as `employees#1` shares the base model's
    physical table; the alias is what keeps the two reads distinct."""
    base = alias.split("#", 1)[0]
    model = manifest.model(base)
    return model.table_reference if model is not None else alias


def _table_source(manifest: Manifest, alias: str) -> exp.Table:
    return exp.alias_(
        exp.to_table(_physical_table(manifest, alias)),
        _identifier(alias),
        table=True,
    )


def _aggregate(plan: LogicalPlan, expression: exp.Expression) -> exp.Expression:
    function = plan.aggregate.function
    if function == "count_distinct":
        return exp.Count(this=exp.Distinct(expressions=[expression]))
    node = _AGGREGATIONS.get(function)
    if node is None:
        raise SqlgenError(
            "unsupported_aggregation",
            f"计划声明了未知折叠方式 {function!r}",
            "折叠方式必须来自契约的 aggregation 词表",
        )
    return node(this=expression)


def _predicate(predicate: Filter) -> exp.Expression:
    """Literal values were gated by ch18's filter contract; parsing them
    here yields a node, never an injected SQL fragment."""
    column = _column(predicate.column)
    if getattr(predicate, "wrap", ""):
        column = exp.Lower(this=column)
    operator = predicate.operator.lower()
    if operator == "is null":
        return exp.Is(this=column, expression=exp.Null())
    if operator == "is not null":
        return exp.Not(this=exp.Is(this=column, expression=exp.Null()))
    try:
        value = sqlfront.parse(predicate.value)
    except sqlfront.SqlglotError as exc:
        raise SqlgenError(
            "invalid_literal",
            f"过滤值 {predicate.value!r} 不是合法字面量：{exc.message}",
            "改用契约允许的数字、字符串、日期或 null 字面量",
        ) from exc
    operators: dict[str, type[exp.Binary]] = {
        "=": exp.EQ,
        "!=": exp.NEQ,
        "<": exp.LT,
        "<=": exp.LTE,
        ">": exp.GT,
        ">=": exp.GTE,
        "like": exp.Like,
    }
    node = operators.get(operator)
    if node is None:
        raise SqlgenError(
            "unsupported_operator",
            f"过滤运算符 {predicate.operator!r} 没有对应的 SQL 节点",
            "改用契约允许的比较运算符",
        )
    return node(this=column, expression=value)


def _ordering(term: str) -> exp.Ordered:
    parts = term.rsplit(None, 1)
    desc = len(parts) == 2 and parts[1].upper() == "DESC"
    name = parts[0] if desc else term
    return exp.Ordered(this=_identifier(name), desc=desc)


def build_select(plan: LogicalPlan, manifest: Manifest) -> exp.Select:
    """The AST constructor. Every node comes from a plan field that has
    already been bound against the manifest, so the generator never has
    to guess a table, a column or a join key."""
    if plan.aggregate.pre_aggregate:
        raise SqlgenError(
            "fanout_ordering",
            "计划含扇出跳，要求先聚合再连接；本章不生成需要优化器下推的结构",
            "收窄连接路径，或把该口径写成契约内的独立指标",
        )
    try:
        measure = sqlfront.parse(plan.aggregate.expression)
    except sqlfront.SqlglotError as exc:
        raise SqlgenError(
            "invalid_caliber",
            f"指标表达式无法解析成 SQL 节点：{exc.message}",
            "检查契约里的计算列展开结果",
        ) from exc

    projections: list[exp.Expression] = []
    for column in plan.project.columns:
        if column.masked:
            # A masked label is a constant, not a column reference. The
            # policy pass already refused plans where the address feeds
            # an aggregate or a predicate; this second check keeps the
            # generator safe for a plan that arrived without that pass.
            if column.source in measure.sql(dialect="duckdb"):
                raise SqlgenError(
                    "masked_aggregate",
                    f"脱敏列 {column.source} 参与聚合，替换会改变计算语义",
                    "改用不含该列的聚合口径，或申请该列的明文授权",
                )
            projections.append(
                exp.alias_(exp.Literal.string(MASK_VALUE), _identifier(column.name))
            )
        elif column.role == "dimension":
            projections.append(
                exp.alias_(
                    _column(ColumnRef.parse(column.source)),
                    _identifier(column.name),
                )
            )
        else:
            projections.append(
                exp.alias_(_aggregate(plan, measure.copy()), _identifier(column.name))
            )

    statement = exp.select(*projections).from_(_table_source(manifest, plan.scan.model))
    for join in plan.joins:
        conditions = [
            exp.EQ(this=_column(condition.left), expression=_column(condition.right))
            for condition in join.conditions
        ]
        on: exp.Expression = conditions[0]
        for condition in conditions[1:]:
            on = exp.And(this=on, expression=condition)
        statement = statement.join(
            _table_source(manifest, join.right),
            on=on,
            join_type="inner",
        )
    if plan.filters:
        where: exp.Expression = _predicate(plan.filters[0])
        for predicate in plan.filters[1:]:
            where = exp.And(this=where, expression=_predicate(predicate))
        statement = statement.where(where)
    if plan.aggregate.group_by:
        statement = statement.group_by(
            *(_column(ref) for ref in plan.aggregate.group_by)
        )
    if plan.project.order_by:
        statement = statement.order_by(
            *(_ordering(term) for term in plan.project.order_by)
        )
    if plan.project.limit is not None:
        statement = statement.limit(plan.project.limit)
    return statement


def unparse_plan(plan: LogicalPlan, manifest: Manifest) -> str:
    """The canonical spelling of a plan: one dialect, one rendering, no
    rewriting. Equality of two unparse results is a property of the AST,
    not of a string template."""
    return sqlfront.canonical(build_select(plan, manifest))


def transpile(sql: str, target_dialect: str) -> str:
    """Dialect conversion at the edge. A successful conversion says the
    text parses in the target dialect; executability is decided later by
    the engine, not here."""
    if target_dialect not in SUPPORTED_DIALECTS:
        raise SqlgenError(
            "unsupported_dialect",
            f"未登记目标方言 {target_dialect!r}",
            f"从 {', '.join(SUPPORTED_DIALECTS)} 中选择",
        )
    try:
        return sqlfront.transpile(sql, target_dialect)
    except sqlfront.SqlglotError as exc:
        raise SqlgenError(
            "transpile_failed",
            f"转译到 {target_dialect!r} 失败：{exc.message}",
            "检查目标方言是否支持该表达式",
        ) from exc


def generate(
    plan: LogicalPlan,
    manifest: Manifest,
    *,
    dialect: str = sqlfront.DEFAULT_DIALECT,
) -> GeneratedSQL:
    """One call from blueprint to an auditable output record."""
    canonical = unparse_plan(plan, manifest)
    return GeneratedSQL(
        canonical=canonical,
        sql=canonical
        if dialect == sqlfront.DEFAULT_DIALECT
        else transpile(canonical, dialect),
        dialect=dialect,
        plan_signature=plan.signature(),
    )


__all__ = [
    "Dialect",
    "GeneratedSQL",
    "SUPPORTED_DIALECTS",
    "SqlgenError",
    "build_select",
    "generate",
    "transpile",
    "unparse_plan",
]
