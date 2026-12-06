"""The semantic SQL lane: a binder and an SQL exporter, not an engine.

ch18's LogicalPlan is a construction IR. Asking it to absorb a SQL text
with a CTE, a window and a UNION would mean writing a decompiler for a
shape that was never meant to be parsed. This module takes the other
route: the model writes SQL that names contract models, and DataFusion's
own parser, binder and analyzer resolve it. Complex statements are not
special cases here — they are what the engine was built to read.

Four checks stand between that freedom and the export. The catalog holds
only contract-generated empty shells and policy-derived views (the
shells are deregistered once the views are built), a sqlglot pass refuses
any table outside that set and any non-select statement, SQLOptions
closes DDL/DML, and the resolved plan's text is recorded as the
signature a replay must match. The last one matters: an auditor can see
the injected row predicate in the plan rather than having to trust that
a rule was traversed. Storage identities are folded out of that text,
so the signature is a property of the query and the policy, not of an
access path.

The compile frontend opens no data source at all. catalog.py builds the
shells from the manifest's column declarations: zero rows, zero file
paths, zero provider registrations. Physical access belongs to the
backend, which is the only component that knows where rows live — a
deployment may keep them behind a connector with no local path. The
bound plan is unparsed to the backend's dialect and that SQL is run by
the backend. A fifth check reviews the exported text's physical table
allowlist before the backend sees it.

The backend is whichever `Connector` the assembly supplied — DuckDB
and SQLite are both executable here. The golden statement is written
independently and compared by row multiset (ch03), never by SQL text,
plan text or row order. ClickHouse remains a rendering-only dialect
target; ch27 owns its frozen text.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import sqlglot
from datafusion import SessionContext, SQLOptions
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

from agentdatum.semantic import sql as sqlfront
from agentdatum.semantic.catalog import register_contract_catalog
from agentdatum.semantic.dfview import (
    ViewSet,
    build_views,
    physical_name,
    sql_identifier,
)
from agentdatum.semantic.graph import RelationshipGraph
from agentdatum.semantic.model import Manifest
from agentdatum.semantic.policy import (
    APPEALS,
    DenialKind,
    PolicyDenial,
    Subject,
)

if TYPE_CHECKING:
    from agentdatum.connectors.base import Connector
    from agentdatum.semantic.pushdown import PushdownSQL
    from agentdatum.tools import RowBatch


LaneErrorKind = Literal[
    "parse_invalid",
    "multiple_statements",
    "not_a_select",
    "write_statement",
    "unqualified_column",
    "unknown_view",
    "table_denied",
    "column_denied",
    "masked_computation",
    "planning_failed",
    "execution_failed",
    "policy_denied",
]

_WRITE_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.Merge,
    exp.Command,
)
# A masked column is a constant in the view. Using it in any of these
# positions changes what is computed, which is worse than a refusal. The
# same discipline as policy._computes(), applied to a SQL text instead of
# to a plan's fields.
_COMPUTE_NODES: tuple[type[exp.Expression], ...] = (
    exp.Where,
    exp.Group,
    exp.Order,
    exp.Having,
    exp.Join,
    exp.Window,
    exp.Binary,
    exp.Func,
)

READ_OPTIONS_HINT = (
    "语义 SQL 只能是一条只读 SELECT；表名必须是契约模型名，"
    "列引用写成 模型.列 或 CTE别名.列。"
)

# A scan node names storage, not a query. A contract-generated empty
# table prints its registered name on one line; the Arrow-materialised
# frames used by earlier catalog builds printed an engine-assigned id
# under a SubqueryAlias. Both are folded into the same two-line shape,
# so the recorded signatures remain replayable after the catalog changed
# from materialisation to pure schema.
_SCAN_ID = re.compile(r"(?<=TableScan: )[0-9a-f]{16,}\b")
_LAZY_SCAN = re.compile(r"(?m)^(?P<i>[ ]*)TableScan: (?P<name>__physical_\w+)[ \t]*$")
_STABLE_SCAN = "<physical>"


def normalize_plan(plan_text: str) -> str:
    """Return the resolved plan with storage identities folded away.

    A signature computed from the raw text would change on every catalog
    rebuild, which makes replay meaningless. The substitution is deliberately
    narrow: projections, predicates, aggregates and the policy predicates
    folded into the view are kept verbatim, so a changed rule still changes
    the signature. The alias line is kept under its registered name, so
    today's contract shells and the old Arrow frames normalise to the
    same text — the frozen recordings stay valid without re-recording.
    """
    folded = _LAZY_SCAN.sub(
        lambda m: (
            f"{m.group('i')}SubqueryAlias: {m.group('name')}\n"
            f"{m.group('i')}  TableScan: {_STABLE_SCAN}"
        ),
        plan_text,
    )
    return _SCAN_ID.sub(_STABLE_SCAN, folded)


class SemanticSQLError(ValueError):
    """A classified refusal from the SQL lane. `denial` carries the rule
    when a policy is the reason, so the tool face can render the same
    explainable rejection lane A produces."""

    def __init__(
        self,
        kind: LaneErrorKind,
        message: str,
        hint: str,
        *,
        denial: PolicyDenial | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint
        self.denial = denial


@dataclass(frozen=True)
class BoundQuery:
    """One statement after binding. `plan_text` is the resolved plan with
    engine-assigned table ids normalised (normalize_plan), and
    `plan_signature` is the digest of exactly that text. Together they let
    the event log say which blueprint was executed, including the policy
    predicates the binder folded into it, and let a replay compare it."""

    sql: str
    views: tuple[str, ...]
    plan_signature: str
    plan_text: str
    columns: tuple[str, ...]
    lane: Literal["semantic_sql"] = "semantic_sql"

    def render(self) -> str:
        return (
            f"[semantic_sql] views={','.join(self.views) or '-'} "
            f"plan={self.plan_signature} columns={len(self.columns)}"
        )

    def event_payload(self) -> dict[str, object]:
        return {
            "lane": self.lane,
            "sql": self.sql,
            "views": list(self.views),
            "plan_signature": self.plan_signature,
            "plan_text": self.plan_text,
            "columns": list(self.columns),
        }


def _denial(
    kind: DenialKind, name: str, target: str, subject: str, reason: str
) -> PolicyDenial:
    return PolicyDenial(kind, name, target, subject, reason, APPEALS[kind])


def _cte_sources(tree: exp.Expression) -> dict[str, str]:
    """One-level alias resolution. A CTE that reads exactly one view maps
    its alias back to that view, so `t.name` is checked as the masked
    address `customers.name` rather than slipping past as an unknown
    qualifier. Nested CTE chains are a declared limit, not a silent pass."""
    mapping: dict[str, str] = {}
    for cte in tree.find_all(exp.CTE):
        alias = cte.alias_or_name
        if not alias:
            continue
        sources = {
            node.name
            for node in cte.this.find_all(exp.Table)
            if node.name and not node.name.startswith("__physical_")
        }
        for source in sources:
            if source in mapping.values() or len(sources) > 1:
                continue
            mapping[alias] = mapping.get(source, source)
    return mapping


def _table_alias_sources(tree: exp.Expression, views: ViewSet) -> dict[str, str]:
    """Resolve `FROM model AS alias` / `JOIN model alias` to its model.

    A model may name the same mixed-case column through a short alias.
    Without this map the canonicalizer sees an unknown qualifier, and
    DataFusion then rejects `f.cdscode` against `f."CDSCode"`. CTE and
    subquery aliases are deliberately not here: their output columns are
    chosen by the query, not by the contract.
    """
    mapping: dict[str, str] = {}
    for table in tree.find_all(exp.Table):
        model = table.name
        if model not in views.names:
            continue
        alias = table.alias_or_name
        if alias and alias != model:
            mapping[alias] = model
    return mapping


# Unique marker: an unqualified name in ORDER BY / GROUP BY / HAVING that
# resolves to a SELECT-list alias (e.g. ORDER BY cnt) is an output name,
# not a contract column. Its defining expression was already checked where
# it was declared. A name in the projection list is never an alias reference
# — it is a real column and must pass the policy door.
_OUTPUT_ALIAS = object()

# A bare column can name a SELECT-list alias only in these clauses. In the
# projection list (under exp.Alias / exp.Select) the same spelling is a real
# column, so treating it as an alias would let a denied column through by
# giving it a matching alias elsewhere in the SELECT.
_ALIAS_REF_CLAUSES: tuple[type[exp.Expression], ...] = (
    exp.Ordered,
    exp.Group,
    exp.Having,
)


def _names_an_output_alias(column: exp.Column, aliases: set[str]) -> bool:
    """True only when the column sits in an alias-reference clause and its
    name is one of this SELECT's output aliases."""
    if column.name.lower() not in aliases:
        return False
    parent = column.parent
    while parent is not None:
        if isinstance(parent, _ALIAS_REF_CLAUSES):
            return True
        if isinstance(parent, (exp.Select, exp.Subquery)):
            return False
        parent = parent.parent
    return False


def _sole_contract_source(sources: dict, views: ViewSet) -> str | None:
    """The one view an unqualified name can belong to, or None if ambiguous."""
    if len(sources) != 1:
        return None
    source = next(iter(sources.values()))
    if isinstance(source, Scope):
        nested = _sole_contract_source(source.sources, views)
        return nested
    if isinstance(source, exp.Table):
        name = source.name
        if name in views.names:
            return name
    return None


def _unqualified_owners(tree: exp.Expression, views: ViewSet) -> dict[int, object]:
    """Resolve every unqualified column to its scope's single view.

    The compile door must not guess which table a bare name came from — a
    wrong guess could hide a denied column. A scope with exactly one source
    leaves no guessing: the name can only be that view's column, so the
    normal policy check applies. SELECT-list aliases are output names and
    are marked separately. Scopes with several sources stay unresolved and
    keep the original refusal.
    """
    root = build_scope(tree)
    if root is None:
        return {}
    scopes = list(root.traverse())
    scope_exprs = [scope.expression for scope in scopes]
    owners: dict[int, object] = {}
    for scope in scopes:
        select = scope.expression
        aliases = {
            node.alias.lower()
            for node in select.expressions
            if isinstance(node, exp.Alias) and node.alias
        }
        sole = _sole_contract_source(scope.sources, views)
        for column in select.find_all(exp.Column):
            if column.table:
                continue
            parent = column.parent
            while parent is not None and not any(
                parent is expr for expr in scope_exprs
            ):
                parent = parent.parent
            # A column inside a nested scope belongs to that scope, not to
            # the enclosing SELECT whose find_all also reaches it.
            if parent is not select:
                continue
            key = id(column)
            if _names_an_output_alias(column, aliases):
                owners[key] = _OUTPUT_ALIAS
            else:
                owners[key] = sole
    return owners


def _cte_column_sources(
    tree: exp.Expression, views: ViewSet
) -> dict[str, dict[str, str]]:
    """Map a CTE's output names back to contract column spellings.

    A CTE alias is not a view, but a column it projects unchanged from a
    single contract view still carries that view's case-sensitive name.
    `y.driverId` against `drivers.driverId` would otherwise stay bare and
    DataFusion would bind it lowercase.
    """
    root = build_scope(tree)
    if root is None:
        return {}
    result: dict[str, dict[str, str]] = {}
    for alias, source in root.sources.items():
        if not isinstance(source, Scope):
            continue
        owner = _sole_contract_source(source.sources, views)
        view = views.view(owner) if owner else None
        if view is None:
            continue
        columns: dict[str, str] = {}
        for projection in source.expression.expressions:
            inner = projection.this if isinstance(projection, exp.Alias) else projection
            name = projection.alias_or_name
            if not isinstance(inner, exp.Column) or inner.table or not name:
                continue
            match = next(
                (c for c in view.columns if c.lower() == inner.name.lower()), None
            )
            if match:
                columns[name.lower()] = match
        if columns:
            result[alias] = columns
    return result


def _computed(node: exp.Column) -> bool:
    parent = node.parent
    while parent is not None:
        if isinstance(parent, _COMPUTE_NODES):
            return True
        parent = parent.parent
    return False


def check_references(sql: str, views: ViewSet) -> tuple[str, ...]:
    """The compile-time door. A statement may name only registered views
    and must be a single read-only SELECT. Every column must resolve to a
    contract view: qualified names use the FROM/CTE alias map, while a bare
    name is accepted only when its scope has a single contract source (or
    when it names a SELECT-list alias). Ambiguous bare names are refused —
    guessing an owner could hide a denied column."""
    try:
        statements = sqlglot.parse(sql, read=sqlfront.DEFAULT_DIALECT)
    except sqlglot.errors.ParseError as exc:
        raise SemanticSQLError(
            "parse_invalid",
            f"语义 SQL 无法解析：{exc}",
            READ_OPTIONS_HINT,
        ) from exc
    if len(statements) != 1 or statements[0] is None:
        raise SemanticSQLError(
            "multiple_statements",
            f"收到 {len(statements)} 条语句，语义通路只接受一条",
            READ_OPTIONS_HINT,
        )
    tree = statements[0]
    for node in tree.walk():
        if isinstance(node, _WRITE_NODES):
            raise SemanticSQLError(
                "write_statement",
                f"语句含写操作 {type(node).__name__}",
                READ_OPTIONS_HINT,
            )
    if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise SemanticSQLError(
            "not_a_select",
            f"顶层节点是 {type(tree).__name__}，不是只读 SELECT",
            READ_OPTIONS_HINT,
        )

    aliases = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
    aliases.update(
        sub.alias_or_name for sub in tree.find_all(exp.Subquery) if sub.alias
    )
    referenced: list[str] = []
    for table in tree.find_all(exp.Table):
        name = table.name
        if not name or name in aliases:
            if not name:
                raise SemanticSQLError(
                    "unknown_view",
                    "表函数或无名表引用不在安全视图集合内",
                    READ_OPTIONS_HINT,
                )
            continue
        rule = views.blocked_rule(name)
        if rule is not None:
            denial = _denial(
                "table_denied",
                rule,
                name,
                views.subject,
                f"语义 SQL 引用了受限模型 {name!r}",
            )
            raise SemanticSQLError(
                "table_denied",
                denial.reason,
                denial.appeal,
                denial=denial,
            )
        if name not in views.names:
            raise SemanticSQLError(
                "unknown_view",
                f"表 {name!r} 不是已注册的安全视图",
                f"可用视图：{'、'.join(sorted(views.names))}",
            )
        if name not in referenced:
            referenced.append(name)

    denied = views.denied_columns()
    masked = views.masked_columns()
    sources = _table_alias_sources(tree, views)
    sources.update(_cte_sources(tree))
    bare = _unqualified_owners(tree, views)
    for column in tree.find_all(exp.Column):
        if not column.table:
            owner = bare.get(id(column))
            if owner is _OUTPUT_ALIAS:
                continue
            if owner is None:
                raise SemanticSQLError(
                    "unqualified_column",
                    f"列 {column.name!r} 未限定所属表，无法判定策略地址",
                    READ_OPTIONS_HINT,
                )
        else:
            owner = sources.get(column.table, column.table)
        address = f"{owner}.{column.name}"
        if address in denied:
            denial = _denial(
                "column_denied",
                "column_policy",
                address,
                views.subject,
                f"语义 SQL 引用了不可见列 {address}",
            )
            raise SemanticSQLError(
                "column_denied",
                denial.reason,
                denial.appeal,
                denial=denial,
            )
        if address in masked and _computed(column):
            denial = _denial(
                "masked_computation",
                "column_policy",
                address,
                views.subject,
                f"脱敏列 {address} 参与聚合、过滤或排序，替换会改变计算语义",
            )
            raise SemanticSQLError(
                "masked_computation",
                denial.reason,
                denial.appeal,
                denial=denial,
            )
    return tuple(referenced)


def canonicalize_sql(sql: str, viewset: ViewSet) -> str:
    """The one normalization pass applied before the policy door.

    Parses once and performs two contract-driven rewrites:

    * column addresses -> the contract's spelling and quoting (DataFusion
      binds quoted view columns case-sensitively, and lowercases a bare
      `district.A3`); qualified names, table aliases, single-source bare
      names and one-hop CTE projections are covered; CTE/subquery aliases
      and unknown qualifiers are left alone.
    * dialect-neutral expression forms (currently SUM of a predicate).

    Keeping them in one pass means one parse/serialize per statement and
    one place where a future cross-dialect equivalence belongs.
    """
    tree = sqlglot.parse_one(sql, read=sqlfront.DEFAULT_DIALECT)
    if tree is None:
        return sql
    aliases = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
    aliases.update(
        sub.alias_or_name for sub in tree.find_all(exp.Subquery) if sub.alias
    )
    table_sources = _table_alias_sources(tree, viewset)
    cte_columns = _cte_column_sources(tree, viewset)
    bare = _unqualified_owners(tree, viewset)
    changed = False
    for column in tree.find_all(exp.Column):
        if not column.table:
            owner = bare.get(id(column))
            if owner is _OUTPUT_ALIAS or owner is None:
                continue
        elif column.table in cte_columns:
            match = cte_columns[column.table].get(column.name.lower())
            if match is None:
                continue
            target = sql_identifier(match)
            current = column.this
            if column.name != match or bool(current.args.get("quoted", False)) != bool(
                target.args.get("quoted", False)
            ):
                column.set("this", target)
                changed = True
            continue
        else:
            if column.table in aliases:
                continue
            owner = table_sources.get(column.table, column.table)
        view = viewset.view(owner)
        if view is None:
            continue
        match = next(
            (name for name in view.columns if name.lower() == column.name.lower()),
            None,
        )
        if match is None:
            continue
        target = sql_identifier(match)
        current = column.this
        # A correctly spelled but unquoted `district.A3` is still read by
        # DataFusion as `district.a3`: bare identifiers are normalized.
        # Quote every contract column that needs it, not only the ones
        # whose case the model got wrong.
        if column.name != match or bool(current.args.get("quoted", False)) != bool(
            target.args.get("quoted", False)
        ):
            column.set("this", target)
            changed = True
    changed = _rewrite_boolean_sums(tree) or changed
    return tree.sql(dialect=sqlfront.DEFAULT_DIALECT) if changed else sql


# Predicate nodes whose truth value SQLite sums as 1/0 but DataFusion
# refuses as a Boolean SUM argument.
_BOOLEAN_PREDICATES: tuple[type[exp.Expression], ...] = (
    exp.EQ,
    exp.NEQ,
    exp.LT,
    exp.LTE,
    exp.GT,
    exp.GTE,
    exp.And,
    exp.Or,
    exp.Not,
    exp.Like,
    exp.ILike,
    exp.Is,
)


def _rewrite_boolean_sums(tree: exp.Expression) -> bool:
    """Dialect-neutral rewrite in place: SUM(predicate) -> SUM(CASE ...).

    The CASE form is identical for both engines and keeps the bound plan
    executable on either backend. Returns whether anything changed so the
    caller can render only when needed.
    """
    changed = False
    for aggregate in tree.find_all(exp.Sum):
        inner = aggregate.this
        if isinstance(inner, _BOOLEAN_PREDICATES):
            aggregate.set(
                "this",
                exp.Case(
                    ifs=[exp.If(this=inner.copy(), true=exp.Literal.number(1))],
                    default=exp.Literal.number(0),
                ),
            )
            changed = True
    return changed


def normalize_dialect_expressions(sql: str) -> str:
    """Public single-rule entry: normalize a statement without a viewset.

    The compile path folds this into canonicalize_case so a statement is
    parsed and rendered once. Kept for callers that need the rewrite on a
    bare SQL string (and for focused tests).
    """
    tree = sqlglot.parse_one(sql, read=sqlfront.DEFAULT_DIALECT)
    if tree is None:
        return sql
    return (
        tree.sql(dialect=sqlfront.DEFAULT_DIALECT)
        if _rewrite_boolean_sums(tree)
        else sql
    )


class DualLaneSession:
    """One subject's compile frontend. DataFusion needs only a schema to
    bind against, and catalog.py derives that schema from the contract —
    no file, no path, no row. Views are built from policy and the empty
    shells are deregistered, so a model-written statement cannot address
    raw storage. Execution is not here — `execute()` renders the bound
    plan as SQL and hands it to the backend."""

    def __init__(
        self,
        connector: Connector,
        manifest: Manifest,
        subject: Subject,
        *,
        graph: RelationshipGraph | None = None,
    ) -> None:
        self.subject = subject
        self.manifest = manifest
        self.connector = connector
        self.viewset = build_views(manifest, subject, graph=graph)
        if not self.viewset.ok:
            first = self.viewset.denials[0]
            raise SemanticSQLError(
                "policy_denied",
                first.reason,
                first.appeal,
                denial=first,
            )
        self.options = (
            SQLOptions()
            .with_allow_ddl(False)
            .with_allow_dml(False)
            .with_allow_statements(False)
        )
        self.context = SessionContext()
        # catalog.py generates empty shells from the manifest and returns
        # the registered-name -> physical-table declaration the Unparser
        # needs. No data source is opened here: the backend owns that.
        self.scan_tables = register_contract_catalog(self.context, manifest)
        for view in self.viewset.views:
            self.context.register_view(view.name, self.context.sql(view.sql))
        for model in manifest.models:
            self.context.deregister_table(physical_name(model.name))

    def render(self) -> str:
        return self.viewset.render()

    def compile(self, sql: str) -> BoundQuery:
        """Parse, gate and bind. Nothing executes here, so a refusal has
        no result set attached to it."""
        canonical = canonicalize_sql(sql, self.viewset)
        referenced = check_references(canonical, self.viewset)
        try:
            frame = self.context.sql_with_options(canonical, self.options)
            plan_text = normalize_plan(frame.logical_plan().display_indent())
            columns = tuple(str(name) for name in frame.schema().names)
        except Exception as exc:
            raise SemanticSQLError(
                "planning_failed",
                f"DataFusion 绑定失败：{exc}",
                "检查列地址是否属于已注册视图，或改写为规范 SQL 形态",
            ) from exc
        signature = hashlib.sha256(plan_text.encode("utf-8")).hexdigest()[:16]
        return BoundQuery(canonical, referenced, signature, plan_text, columns)

    def unparse(self, sql: str, *, dialect: str | None = None) -> PushdownSQL:
        """The execution exit: bind, then unparse to the backend's SQL.

        `compile()` still runs the reference gate and records the plan
        signature. The second bind only recovers the LogicalPlan object
        the Unparser walks; it does not execute anything. The rendered
        text is what the backend receives, so the policy predicates the
        views folded into the plan travel with the statement.
        """
        from agentdatum.semantic.pushdown import to_target_sql

        bound = self.compile(sql)
        # Bind the canonical text, not the model's original spelling:
        # otherwise a lowercased mixed-case column passes the gate after
        # canonicalization and then fails in this second bind.
        frame = self.context.sql_with_options(bound.sql, self.options)
        return to_target_sql(
            frame.logical_plan(),
            self.scan_tables,
            dialect=dialect or self.connector.dialect,
        )

    def check_exported(self, exported: PushdownSQL) -> None:
        """The fifth gate runs on the text the engine will actually see.

        Catalog isolation protects the binder, but an unparsed statement
        addresses physical tables directly. Read-only shape was already
        settled by `compile()` and SQLOptions; this pass refuses an
        unmapped registered name or a table outside the manifest, so a
        broken view expansion cannot turn into a silent backend read.
        """
        try:
            tree = sqlglot.parse_one(exported.sql, read=exported.dialect)
        except Exception as exc:
            raise SemanticSQLError(
                "planning_failed",
                f"导出 SQL 无法按 {exported.dialect} 解析：{exc}",
                "检查 Unparser 与 sqlglot 的方言适配",
            ) from exc
        allowed = set(self.scan_tables.values())
        for table in tree.find_all(exp.Table):
            name = table.name
            if name.startswith("__physical_") or name not in allowed:
                raise SemanticSQLError(
                    "table_denied",
                    f"导出语句引用了未授权的物理表 {name!r}",
                    "检查表名映射与视图展开；不把无法归属的存储交给后端",
                )

    def execute(self, bound: BoundQuery, *, row_cap: int = 200) -> RowBatch:
        """Render the bound statement to SQL and let the backend run it.

        The statement comes from `bound.sql`, never a fresh argument: a
        text that drifts after the plan was recorded would break the
        audit link. DataFusion does not appear in this method at all.
        """
        from agentdatum.tools import RowBatch

        exported = self.unparse(bound.sql)
        self.check_exported(exported)
        try:
            result = self.connector.execute(exported.sql, row_cap=row_cap)
        except Exception as exc:
            raise SemanticSQLError(
                "execution_failed",
                f"后端执行失败：{exc}",
                "检查目标方言与物理表名；失败不产生结果集",
            ) from exc
        return RowBatch(result.rows, result.columns, result.truncated)

    def run(self, sql: str, *, row_cap: int = 200) -> tuple[BoundQuery, RowBatch]:
        bound = self.compile(sql)
        return bound, self.execute(bound, row_cap=row_cap)

    def pushdown(self, sql: str, *, dialect: str = "clickhouse") -> PushdownSQL:
        """Export-only form of `unparse()`, kept for the frozen ClickHouse
        golden suite. It is a rendering target, not a second execution
        path; the live backend uses `self.connector.dialect` by default."""
        return self.unparse(sql, dialect=dialect)


class DualLanePool:
    """One compile frontend per subject. The catalog is now pure schema,
    but caching by the full subject identity still keeps a change of
    attributes from reusing another scope's views."""

    def __init__(
        self,
        connector: Connector,
        manifest: Manifest,
        *,
        graph: RelationshipGraph | None = None,
    ) -> None:
        self._connector = connector
        self._manifest = manifest
        self._graph = graph
        self._sessions: dict[
            tuple[str, tuple[tuple[str, str], ...]], DualLaneSession
        ] = {}

    def session(self, subject: Subject) -> DualLaneSession:
        key = (subject.name, tuple(sorted(subject.attributes.items())))
        if key not in self._sessions:
            self._sessions[key] = DualLaneSession(
                self._connector,
                self._manifest,
                subject,
                graph=self._graph,
            )
        return self._sessions[key]


# Backwards-compatible name for callers/tests that import the older helper.
canonicalize_case = canonicalize_sql

__all__ = [
    "BoundQuery",
    "DualLanePool",
    "DualLaneSession",
    "LaneErrorKind",
    "READ_OPTIONS_HINT",
    "SemanticSQLError",
    "canonicalize_sql",
    "check_references",
    "normalize_dialect_expressions",
    "normalize_plan",
]
