"""The gate between a checked statement and the engine that runs it.

ch19's output contract asks three questions about a statement's text:
is it one readable SELECT, do its names exist, does its shape match the
blueprint. It deliberately does not ask whether comparing a TIMESTAMP
column to a bare string means what the author intended, whether a join
key was ever declared, whether the table is on the allowlist, or how
many rows the engine is about to touch. Those four questions plus the
plan-side address check are what this module adds.

The five checks run together, not as a short-circuiting ladder. A type
mismatch and an undeclared join are independent facts, and a repair loop
needs all of them in one report; the output contract's checks are
ordered because a later check is meaningless when an earlier one fails.
Only a statement that cannot be parsed at all short-circuits.

Two disciplines keep the gate honest. Reference checking looks at the
LogicalPlan's bound addresses as well as the text, because ch19's
plan_equivalent compares counts and names, not addresses: a plan that
carries a phantom column can still produce a structurally valid SQL
shape. And the cost check never refuses anything. It is an order-of-
magnitude warning built on a row-count snapshot that may be stale;
using an estimate as a hard gate would turn a heuristic into a wrong
answer with a confident face.

WrenAI splits the same idea into two commands: `dry-plan` expands the
MDL SQL without a database, `dry-run` validates the expanded statement
against the data source with EXPLAIN or LIMIT 0. Both are opt-in steps
an agent is told to follow. Here the check is on the only execution
path the tool face exposes, and the report is structured data rather
than an "OK" string, so a refusal can be attributed in the event log.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from sqlglot import exp

from agentdatum.semantic import sql as sqlfront
from agentdatum.semantic.contract import sqlglot_parse
from agentdatum.semantic.graph import RelationshipGraph
from agentdatum.semantic.model import TYPE_FAMILIES, Manifest
from agentdatum.semantic.plan import ColumnRef, LogicalPlan
from agentdatum.semantic.policy import TablePolicy

CheckName = Literal["references", "types", "relationships", "permissions", "cost"]
CheckState = Literal["passed", "failed", "not_applicable"]
LiteralKind = Literal["string", "number", "timestamp", "date", "boolean", "null"]
RuleVerdict = Literal["allow", "timestamp_literal", "type_mismatch"]
DiagnosisKind = Literal[
    "unparseable",
    "unknown_reference",
    "unknown_table",
    "unknown_column",
    "plan_sql_mismatch",
    "timestamp_literal",
    "type_mismatch",
    "enum_case",
    "enum_value",
    "undeclared_join",
    "join_type_mismatch",
    "unauthorized_table",
]

CHECK_ORDER: tuple[CheckName, ...] = (
    "references",
    "types",
    "relationships",
    "permissions",
    "cost",
)

# A row-count snapshot scales by one order of magnitude per join and is
# discounted once per filter predicate. These are engineering constants,
# not measured selectivities; the output is a magnitude, never a bill.
JOIN_FACTOR = 10
FILTER_SELECTIVITY = 0.5
DEFAULT_ROW_WARNING_THRESHOLD = 1_000_000

# The comparability table is deliberately explicit and deliberately
# small. Anything not named here is refused; no engine's implicit
# conversion table is consulted, because that table differs per engine.
COMPARABLE_KINDS: dict[str, frozenset[LiteralKind]] = {
    "integer": frozenset({"number", "null"}),
    "decimal": frozenset({"number", "null"}),
    "float": frozenset({"number", "null"}),
    "varchar": frozenset({"string", "null"}),
    "timestamp": frozenset({"timestamp", "date", "null"}),
    "date": frozenset({"date", "timestamp", "null"}),
    "boolean": frozenset({"boolean", "null"}),
}

# A bare string against a temporal column executes on DuckDB, but the
# spelling decides the answer: it is a typed-literal problem, not a
# syntax error. An ISO 8601 string is the exception — one spelling,
# zero ambiguity, and the form every engine and every golden SQL in
# the wild writes (`date_col >= '2024-01-01'`). The timestamp cast the
# old hint recommended (`TIMESTAMP '...'`) is not even legal SQLite,
# so a model that obeyed the hint failed the grade: the hint now names
# a portable spelling instead.
TYPED_LITERAL_PAIRS = frozenset({("timestamp", "string"), ("date", "string")})

_ISO_TEMPORAL = re.compile(
    r"^\d{4}-\d{2}-\d{2}"
    r"(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?)?$"
)


def _is_iso_temporal(text: str) -> bool:
    """True when a string literal has exactly one reading as a temporal
    value. `24/08/2016` and `Aug 2016` stay refused: the engine may
    parse them, but which half is the day is a locale bet the gate
    must not take. The date half alone is also accepted for timestamp
    columns: midnight of that day is the only sensible reading."""
    return _ISO_TEMPORAL.match(text) is not None


_COMPARISONS: tuple[type[exp.Expression], ...] = (
    exp.EQ,
    exp.NEQ,
    exp.LT,
    exp.LTE,
    exp.GT,
    exp.GTE,
)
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
_IDENT = re.compile(r"^[A-Za-z_]\w*$")


@dataclass(frozen=True)
class EnumDomain:
    """A declared low-cardinality column and its normalised values. The
    physical data mixes case, so the rule is about the comparison form
    (`lower(column) = 'value'`), not about a list of acceptable spellings.
    Domains are declared, never sampled: sampling would make the gate's
    answer depend on when the snapshot was taken."""

    column: str
    values: frozenset[str]
    normalizer: str = "lower"

    def to_dict(self) -> dict[str, object]:
        return {
            "column": self.column,
            "values": sorted(self.values),
            "normalizer": self.normalizer,
        }


DEFAULT_ENUM_DOMAINS: tuple[EnumDomain, ...] = (
    EnumDomain(
        "orders.sts",
        frozenset({"paid", "refunded", "pending", "cancelled"}),
    ),
    EnumDomain(
        "orders.pay_channel",
        frozenset({"alipay", "wxpay", "card"}),
    ),
    EnumDomain(
        "customers.level",
        frozenset({"bronze", "silver", "gold"}),
    ),
)

DEFAULT_ALLOWED_TABLES = frozenset(
    {"customers", "orders", "refunds", "products", "order_items", "events"}
)


@dataclass(frozen=True)
class DryPolicy:
    """Everything the gate is allowed to decide that is not in the
    manifest: which tables this run may read, which columns need a
    normalised enum comparison, where the advisory line sits, and the
    physical join-key pairs the source itself declares.

    ch23 moved row and column rules into the manifest and applies them
    during compilation. What remains here is a second, subject-agnostic
    gate: models denied to every subject are also refused on the text
    layer, so a raw statement cannot reach the engine even if it was
    assembled outside the compiled lane. The allowlist alone could not
    express that — a protected model is declared in the contract now.

    `physical_join_pairs` are `Table.column = Table.column` addresses
    the data source vouches for (SQLite's foreign keys, including
    parallel ones the relationship graph cannot carry). The
    relationships check treats them as declared ground: a key pair
    from this set passes without a manifest relationship behind it,
    because the physical schema is the fact being checked against.
    The default is empty — the in-memory fixtures declare no FK, so
    nothing is silently waved through there."""

    allowed_tables: frozenset[str] = DEFAULT_ALLOWED_TABLES
    enum_domains: tuple[EnumDomain, ...] = DEFAULT_ENUM_DOMAINS
    row_warning_threshold: int = DEFAULT_ROW_WARNING_THRESHOLD
    denied_tables: frozenset[str] = frozenset()
    physical_join_pairs: frozenset[frozenset[str]] = frozenset()

    @classmethod
    def for_manifest(
        cls,
        manifest: Manifest,
        physical_join_pairs: frozenset[frozenset[str]] = frozenset(),
    ) -> DryPolicy:
        """The default authorisation set is exactly what the contract
        declares, minus the models a global table rule denies. A
        physically present but undeclared table is outside the set; a
        declared but globally denied one is outside it too."""
        denied = frozenset(
            rule.model
            for rule in manifest.policies
            if isinstance(rule, TablePolicy) and rule.subject == "*"
        )
        return cls(
            allowed_tables=frozenset(m.table_reference for m in manifest.models),
            denied_tables=denied,
            physical_join_pairs=physical_join_pairs,
        )

    def allows(self, table: str) -> bool:
        return table in self.allowed_tables and table not in self.denied_tables

    def domain_for(self, address: str) -> EnumDomain | None:
        for domain in self.enum_domains:
            if domain.column == address:
                return domain
        return None

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed_tables": sorted(self.allowed_tables),
            "denied_tables": sorted(self.denied_tables),
            "enum_domains": [d.to_dict() for d in self.enum_domains],
            "row_warning_threshold": self.row_warning_threshold,
            "physical_join_pairs": sorted(
                sorted(pair) for pair in self.physical_join_pairs
            ),
        }


@dataclass(frozen=True)
class TableStats:
    """A row-count snapshot taken at assembly time. dry-plan itself never
    queries the business tables, so a stale snapshot is possible — the
    reason the cost check is advisory only."""

    rows: dict[str, int]

    @classmethod
    def from_connector(cls, connector: object, tables: tuple[str, ...]) -> TableStats:
        """One count per table, nothing else — through the connector, the
        one execution exit. Identifiers are gated even though they come
        from a validated manifest: a count query is still assembled as
        text inside the connector."""
        counts = connector.row_counts(tables)
        return cls({table: int(count) for table, count in counts.items()})

    @classmethod
    def empty(cls) -> TableStats:
        return cls({})

    def rows_of(self, table: str) -> int:
        return self.rows.get(table, 0)

    def to_dict(self) -> dict[str, int]:
        return dict(self.rows)


@dataclass(frozen=True)
class Diagnosis:
    """A classified refusal with the rule that made it, what that rule
    expected, what it saw, and a hint the caller can act on. `rule` is a
    stable identifier, not prose: a repair loop can count refusals by
    rule, and the event log can attribute a stop without parsing text.
    `hint` carries ch07's retry_hint semantics into the plan layer."""

    kind: DiagnosisKind
    check: CheckName
    rule: str
    expected: str
    observed: str
    message: str
    hint: str

    def to_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "check": self.check,
            "rule": self.rule,
            "expected": self.expected,
            "observed": self.observed,
            "message": self.message,
            "hint": self.hint,
        }

    def render(self) -> str:
        return (
            f"  ! {self.kind}: {self.message}\n"
            f"    rule: {self.rule}  expected: {self.expected}  "
            f"observed: {self.observed}\n"
            f"    fix: {self.hint}"
        )


@dataclass(frozen=True)
class DryCheck:
    check: CheckName
    state: CheckState
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"check": self.check, "state": self.state, "detail": self.detail}


@dataclass(frozen=True)
class CostEstimate:
    """An advisory magnitude, never a refusal. `magnitude` is the decimal
    order of `estimated_rows`, which is what a budget warning needs; the
    integer itself is not a prediction."""

    tables: tuple[str, ...]
    scanned_rows: int
    joins: int
    filters: int
    estimated_rows: int
    magnitude: int
    threshold: int

    @property
    def warned(self) -> bool:
        return self.estimated_rows >= self.threshold

    def render(self) -> str:
        state = "WARNING" if self.warned else "quiet"
        return (
            f"  estimate        tables={','.join(self.tables)} "
            f"scanned={self.scanned_rows} joins={self.joins} "
            f"filters={self.filters} estimated={self.estimated_rows} "
            f"magnitude=1e{self.magnitude} {state}"
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "tables": list(self.tables),
            "scanned_rows": self.scanned_rows,
            "joins": self.joins,
            "filters": self.filters,
            "estimated_rows": self.estimated_rows,
            "magnitude": self.magnitude,
            "threshold": self.threshold,
            "warned": self.warned,
        }


@dataclass(frozen=True)
class DryReport:
    """One audited statement. `ok` means no deterministic rule was
    broken; a cost warning does not change it, and a raw path has no
    blueprint to compare addresses against, which the report says so.

    `soft_warnings` carries refusals the gate declined to make: a
    situation where the gate's premise (a declared relationship) is
    simply absent, not contradicted. They land in the report the way
    the cost estimate does — recorded, advisory, never failing `ok`."""

    sql: str
    checks: tuple[DryCheck, ...]
    diagnoses: tuple[Diagnosis, ...]
    estimate: CostEstimate | None = None
    soft_warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return all(result.state != "failed" for result in self.checks)

    @property
    def warnings(self) -> tuple[str, ...]:
        if self.estimate is None or not self.estimate.warned:
            return self.soft_warnings
        return (
            f"estimated ~1e{self.estimate.magnitude} rows exceeds "
            f"threshold {self.estimate.threshold}",
            *self.soft_warnings,
        )

    def render(self) -> str:
        lines = [f"dry-plan: {'PASS' if self.ok else 'FAIL'}"]
        lines.extend(f"  {c.check:14} {c.state:14} {c.detail}" for c in self.checks)
        if self.estimate is not None:
            lines.append(self.estimate.render())
        for diagnosis in self.diagnoses:
            lines.append(diagnosis.render())
        for warning in self.warnings:
            lines.append(f"  ~ {warning} (advisory only, not a refusal)")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "sql": self.sql,
            "checks": [c.to_dict() for c in self.checks],
            "diagnoses": [d.to_dict() for d in self.diagnoses],
            "estimate": self.estimate.to_dict() if self.estimate else None,
            "warnings": list(self.warnings),
        }

    def event_payload(self) -> dict[str, object]:
        """The shape written to the session log on a refusal. Keeping the
        whole report, not just the first hint, is what makes trace()
        able to attribute a stop to its rule weeks later."""
        payload = self.to_dict()
        first = self.diagnoses[0] if self.diagnoses else None
        payload["kind"] = first.kind if first else "unparseable"
        payload["rule"] = first.rule if first else "parse/statement"
        payload["check"] = first.check if first else "references"
        return payload


@dataclass(frozen=True)
class _Catalog:
    """Names the contract and the physical directory jointly recognise.
    Physical columns join the set so a statement reading a real but
    undeclared column is not waved through by the manifest alone."""

    tables: frozenset[str]
    columns: dict[str, frozenset[str]]
    physical: bool

    def knows_column(self, owner: str, column: str) -> bool:
        known = self.columns.get(owner)
        return known is not None and column in known


def _catalog(manifest: Manifest, connector: object | None) -> _Catalog:
    tables: set[str] = set()
    columns: dict[str, set[str]] = {}
    for model in manifest.models:
        tables.add(model.table_reference)
        names = {column.name for column in model.columns}
        columns[model.name] = set(names)
        columns.setdefault(model.table_reference, set()).update(names)
    if connector is not None:
        for table_name, physical in connector.catalog().items():
            tables.add(str(table_name))
            columns.setdefault(str(table_name), set()).update(physical)
    return _Catalog(
        frozenset(tables),
        {key: frozenset(value) for key, value in columns.items()},
        connector is not None,
    )


def _family(type_name: str) -> str | None:
    head = re.match(r"\w+", type_name.strip().lower())
    if head is None:
        return None
    for family, members in TYPE_FAMILIES.items():
        if head.group(0) in members:
            return family
    return None


def _column(manifest: Manifest, alias: str, name: str) -> tuple[str, str] | None:
    """Resolve a qualified column to (declared type, model name). A
    calculated column has no physical column but still has a declared
    type, so it is usable in a type rule."""
    base = alias.split("#", 1)[0]
    model = manifest.model(base)
    if model is None:
        for candidate in manifest.models:
            if candidate.table_reference == base:
                model = candidate
                break
    if model is None:
        return None
    column = model.column(name)
    if column is None:
        return None
    return column.type, model.name


def _literal(node: exp.Expression) -> tuple[LiteralKind | None, str]:
    """Classify a comparison side. A function call or another column is
    not a literal and yields None: the gate checks literal-vs-column
    comparisons only, never expressions it cannot interpret."""
    if isinstance(node, exp.Null):
        return "null", "NULL"
    if isinstance(node, exp.Boolean):
        return "boolean", str(node.this).lower()
    if isinstance(node, exp.Literal):
        kind: LiteralKind = "string" if node.args.get("is_string", False) else "number"
        return kind, str(node.this)
    if isinstance(node, exp.Cast):
        target = node.args.get("to")
        name = target.sql().upper() if isinstance(target, exp.DataType) else ""
        if "TIMESTAMP" in name or "DATETIME" in name:
            return "timestamp", node.sql()
        if "DATE" in name:
            return "date", node.sql()
    return None, node.sql()


def _column_side(
    node: exp.Expression, owner_hint: str | None
) -> tuple[str | None, bool]:
    """(address, normalised) for a comparison side. `LOWER(col)` is the
    one accepted normalisation; it is the spelling the manifest's own
    calibers use. A bare column is resolved only for a single-table
    statement — on a join an unqualified name is ambiguous, and guessing
    an owner would make the type rule itself unreliable."""
    if isinstance(node, exp.Column):
        owner = node.table or owner_hint
        if owner:
            return f"{owner}.{node.name}", False
    if isinstance(node, exp.Lower) and isinstance(node.this, exp.Column):
        column = node.this
        owner = column.table or owner_hint
        if owner:
            return f"{owner}.{column.name}", True
    return None, False


def _parse(sql: str) -> tuple[exp.Select | None, Diagnosis | None]:
    try:
        statements = sqlglot_parse(sql)
    except sqlfront.SqlglotError as exc:
        return None, Diagnosis(
            "unparseable",
            "references",
            "parse/statement",
            "单条可解析的 SELECT",
            exc.message,
            f"语句无法解析：{exc.message}",
            exc.fix,
        )
    if len(statements) != 1:
        return None, Diagnosis(
            "unparseable",
            "references",
            "parse/statement",
            "单条 SELECT",
            f"{len(statements)} 条语句",
            "待执行文本不是单条语句",
            "提交单条 SELECT 语句",
        )
    tree = statements[0]
    for node in tree.walk():
        if isinstance(node, _WRITE_NODES):
            return None, Diagnosis(
                "unparseable",
                "references",
                "parse/read_only",
                "只读 SELECT",
                type(node).__name__,
                f"语句含写操作 {type(node).__name__}",
                "提交只读 SELECT 语句",
            )
    if not isinstance(tree, exp.Select):
        return None, Diagnosis(
            "unparseable",
            "references",
            "parse/statement",
            "SELECT 根节点",
            type(tree).__name__,
            f"根节点是 {type(tree).__name__}",
            "提交单条 SELECT 语句",
        )
    return tree, None


def _plan_refs(plan: LogicalPlan) -> tuple[str, ...]:
    """Every bound address in the blueprint. The aggregate's expression
    is parsed for its column refs too: calculated columns were inlined at
    compile time, so their physical addresses live there."""
    refs: list[str] = []

    def add(text: str) -> None:
        if text not in refs:
            refs.append(text)

    for join in plan.joins:
        for condition in join.conditions:
            add(condition.left.render())
            add(condition.right.render())
    for ref in plan.aggregate.group_by:
        add(ref.render())
    for predicate in plan.filters:
        add(predicate.column.render())
    for column in plan.project.columns:
        if column.role == "dimension":
            add(ColumnRef.parse(column.source).render())
    for text in sqlfront.column_refs(sqlfront.parse(plan.aggregate.expression)):
        add(text)
    return tuple(refs)


def _alias_owners(tree: exp.Select) -> dict[str, str]:
    """`FROM orders o` makes `o.cust_id` a reference to orders. The
    statement's own text carries the mapping; resolving it is reading,
    not guessing — a qualifier the FROM never declares stays unknown
    and keeps its refusal."""
    owners: dict[str, str] = {}
    for table in tree.find_all(exp.Table):
        alias = table.alias
        if alias and alias != table.name:
            owners[alias] = table.name
    return owners


def _check_references(
    tree: exp.Select,
    plan: LogicalPlan | None,
    manifest: Manifest,
    catalog: _Catalog,
) -> tuple[list[Diagnosis], str]:
    found: list[Diagnosis] = []
    seen: set[tuple[str, str]] = set()

    def add(diagnosis: Diagnosis) -> None:
        key = (diagnosis.kind, diagnosis.observed)
        if key not in seen:
            seen.add(key)
            found.append(diagnosis)

    tables = list(tree.find_all(exp.Table))
    columns = list(tree.find_all(exp.Column))
    for table in tables:
        if table.name not in catalog.tables:
            add(
                Diagnosis(
                    "unknown_table",
                    "references",
                    f"reference/table:{table.name}",
                    "契约或物理目录中存在的表",
                    table.name,
                    f"表 {table.name!r} 不在契约与物理目录中",
                    "改用契约内已声明的模型或物理表",
                )
            )
    owner_hint = _owner_hint(tree)
    alias_owners = _alias_owners(tree)
    aliases = {
        expression.alias_or_name
        for expression in tree.expressions
        if isinstance(expression, exp.Alias)
    }
    for column in columns:
        if column.name == "*":
            # `t.*` reads every column of t; the FROM clause already
            # decided t exists. There is no single name to look up.
            continue
        owner = column.table
        if not owner:
            # An unqualified name is an output alias or, on a single-table
            # statement, a column of that table. A join leaves it ambiguous;
            # guessing an owner there would make the check itself unreliable.
            if owner_hint is None or column.name in aliases:
                continue
            owner = owner_hint
        resolved = alias_owners.get(owner, owner)
        if not catalog.knows_column(resolved, column.name):
            known = catalog.columns.get(resolved)
            rule = "reference/owner" if known is None else f"reference/{resolved}"
            add(
                Diagnosis(
                    "unknown_column",
                    "references",
                    rule,
                    "契约与物理目录中存在的列",
                    f"{owner}.{column.name}",
                    f"列 {owner}.{column.name} 不在契约与物理目录中",
                    "改用契约内已声明的列；计算列不能被 SQL 直接引用",
                )
            )
    if plan is None:
        return found, f"{len(columns)} column refs, raw path (no plan)"

    aliases = {table.alias_or_name.split("#", 1)[0] for table in tables} | {
        table.name for table in tables
    }
    missing = sorted(set(plan.models) - aliases)
    if missing:
        add(
            Diagnosis(
                "plan_sql_mismatch",
                "references",
                "reference/plan_models",
                f"计划声明的模型 {','.join(plan.models)} 都在 FROM / JOIN 中",
                f"文本中缺少 {','.join(missing)}",
                "待执行文本的模型集合与逻辑计划不一致",
                "重新由计划生成语句，不要手工改写 FROM / JOIN",
            )
        )
    for address in _plan_refs(plan):
        owner, name = address.split(".", 1)
        if _column(manifest, owner, name) is None:
            add(
                Diagnosis(
                    "unknown_reference",
                    "references",
                    f"reference/bound:{address}",
                    "契约内已声明的 模型.列",
                    address,
                    f"计划引用 {address} 不在契约中",
                    "改用契约内已声明的列，或把该列补进 manifest 并重新通过装配期校验",
                )
            )
    return found, f"{len(_plan_refs(plan))} bound refs, {len(columns)} column refs"


def _verdict(family: str, kind: LiteralKind) -> RuleVerdict:
    if (family, kind) in TYPED_LITERAL_PAIRS:
        return "timestamp_literal"
    if kind in COMPARABLE_KINDS.get(family, frozenset()):
        return "allow"
    return "type_mismatch"


def _owner_hint(tree: exp.Select) -> str | None:
    tables = list(tree.find_all(exp.Table))
    return tables[0].alias_or_name if len(tables) == 1 else None


def _check_types(
    tree: exp.Select, manifest: Manifest, policy: DryPolicy
) -> tuple[list[Diagnosis], str]:
    found: list[Diagnosis] = []
    comparisons = 0
    owner_hint = _owner_hint(tree)
    for node in tree.walk():
        if not isinstance(node, _COMPARISONS):
            continue
        left, right = node.this, node.expression
        address, normalised = _column_side(left, owner_hint)
        kind, text = _literal(right)
        if address is None or kind is None:
            address, normalised = _column_side(right, owner_hint)
            kind, text = _literal(left)
        if address is None or kind is None:
            continue
        comparisons += 1
        owner, name = address.split(".", 1)
        resolved = _column(manifest, owner, name)
        if resolved is None:
            # The references check owns this diagnosis; repeating it here
            # would turn one broken name into two less useful failures.
            continue
        declared, model_name = resolved
        family = _family(declared)
        if family is None:
            continue
        rule = f"comparability/{family}<-{kind}"
        verdict = _verdict(family, kind)
        if verdict == "timestamp_literal":
            if not _is_iso_temporal(text):
                # ISO 8601 is the one string form with a single reading;
                # refusing it taught models to emit SQLite-illegal casts
                # (BIRD q1177). Anything else keeps the refusal.
                found.append(
                    Diagnosis(
                        "timestamp_literal",
                        "types",
                        rule,
                        "ISO 8601 形状的时间字面量",
                        text,
                        f"{address} 是 {declared} 列，{text!r} 的拼写有歧义",
                        f"改写为 {name} = 'YYYY-MM-DD' 或 "
                        f"{name} = 'YYYY-MM-DD HH:MM:SS'（ISO 8601，跨引擎可移植）",
                    )
                )
            continue
        if verdict == "type_mismatch":
            found.append(
                Diagnosis(
                    "type_mismatch",
                    "types",
                    rule,
                    f"{family} 列对应的字面量类型",
                    f"{kind} ({text})",
                    f"{address} 是 {declared} 列，与 {kind} 字面量不可比",
                    "改用与列类型同族的字面量，或由契约显式声明转换",
                )
            )
            continue
        if kind != "string":
            continue
        domain = policy.domain_for(address) or policy.domain_for(f"{model_name}.{name}")
        if domain is None:
            continue
        if not normalised:
            found.append(
                Diagnosis(
                    "enum_case",
                    "types",
                    f"enum/{domain.column}/normalizer",
                    f"{domain.normalizer}({domain.column}) = '规范值'",
                    f"{address} = '{text}'",
                    f"{address} 是大小写混杂的枚举列，裸列比较会漏行",
                    f"改写为 {domain.normalizer}({address}) = '{text.lower()}'",
                )
            )
        elif text != text.lower():
            found.append(
                Diagnosis(
                    "enum_case",
                    "types",
                    f"enum/{domain.column}/case",
                    "小写规范值",
                    text,
                    f"{domain.column} 的规范值必须小写",
                    f"改用 '{text.lower()}'",
                )
            )
        elif text not in domain.values:
            found.append(
                Diagnosis(
                    "enum_value",
                    "types",
                    f"enum/{domain.column}/value",
                    "/".join(sorted(domain.values)),
                    text,
                    f"{text!r} 不在 {domain.column} 的声明值域内",
                    f"从 {domain.column} 的声明值域中取值",
                )
            )
    return found, f"{comparisons} comparisons, {len(found)} rejections"


def _declared_pairs(graph: RelationshipGraph) -> frozenset[frozenset[str]]:
    """All equality key pairs the ch18 graph can produce, in both
    directions and with instance suffixes removed. A self-join alias
    `orders#0` names the same declared key as `orders`."""
    pairs: set[frozenset[str]] = set()
    for node in graph.nodes:
        for step in graph.steps(node):
            for condition in step.conditions:
                left = re.sub(r"#\d+", "", condition.left.render())
                right = re.sub(r"#\d+", "", condition.right.render())
                pairs.add(frozenset({left, right}))
    return frozenset(pairs)


def _declared_table_pairs(graph: RelationshipGraph) -> frozenset[frozenset[str]]:
    """Table pairs the contract has any relationship for. Distinguishes
    a contradiction (the pair is declared, the key pair is not — refuse)
    from silence (the pair is not declared at all — the gate has no
    premise to judge on, so the fact is recorded, not refused)."""
    pairs: set[frozenset[str]] = set()
    for rel in graph._manifest.relationships:  # noqa: SLF001 — same package pair
        pairs.add(frozenset({rel.left, rel.right}))
    return frozenset(pairs)


def _base_address(column: exp.Column) -> str:
    owner = column.table.split("#", 1)[0] if column.table else ""
    return f"{owner}.{column.name}"


def _check_relationships(
    tree: exp.Select, manifest: Manifest, graph: RelationshipGraph, policy: DryPolicy
) -> tuple[list[Diagnosis], str, list[str]]:
    """Three calibers, one per join, and the middle one is the only
    refusal. A key pair the contract or the physical schema vouches for
    passes. A join between two models the contract does relate, on a
    key pair neither declares, contradicts the contract — refuse, the
    model needs the declared pair or a manifest amendment. A join
    between two models the contract has no relationship for at all is
    silence, not contradiction: the gate's premise is absent, so the
    join is recorded as a soft warning and allowed. The physical set
    carries the parallel keys (home and away) the one-relationship-per-
    -pair graph cannot; both sets are assembly-time facts, so which
    caliber a join hits never changes within a run."""
    found: list[Diagnosis] = []
    soft: list[str] = []
    declared = _declared_pairs(graph)
    known_pairs = declared | policy.physical_join_pairs
    declared_tables = _declared_table_pairs(graph)
    joins = list(tree.find_all(exp.Join))
    for join in joins:
        on = join.args.get("on")
        pairs: list[tuple[exp.Column, exp.Column]] = []
        if on is not None:
            for node in on.walk():
                if (
                    isinstance(node, exp.EQ)
                    and isinstance(node.this, exp.Column)
                    and isinstance(node.expression, exp.Column)
                ):
                    pairs.append((node.this, node.expression))
        if not pairs:
            found.append(
                Diagnosis(
                    "undeclared_join",
                    "relationships",
                    "relationship/equality_key",
                    "至少一对契约或物理外键声明的等值连接键",
                    on.sql() if on is not None else "(no ON clause)",
                    "连接没有等值键",
                    "在连接条件里写出等值比较，或改用语义编译路径生成连接",
                )
            )
            continue
        for left, right in pairs:
            address_l, address_r = _base_address(left), _base_address(right)
            pair = frozenset({address_l, address_r})
            if pair in known_pairs:
                continue
            table_l, table_r = (
                address_l.split(".", 1)[0],
                address_r.split(".", 1)[0],
            )
            if frozenset({table_l, table_r}) in declared_tables:
                found.append(
                    Diagnosis(
                        "undeclared_join",
                        "relationships",
                        "relationship/declared_pair",
                        "关系图中已声明的键对",
                        f"{address_l} = {address_r}",
                        "连接键与契约声明的关系矛盾",
                        "改用契约声明的键对，或走语义编译路径由关系图求解",
                    )
                )
                continue
            soft.append(
                f"表对 {table_l}/{table_r} 没有契约声明的关系，"
                f"连接键 {address_l} = {address_r} 按物理语义放行"
            )
        for left, right in pairs:
            address_l, address_r = _base_address(left), _base_address(right)
            types = [
                _column(manifest, address.split(".", 1)[0], address.split(".", 1)[1])
                for address in (address_l, address_r)
            ]
            if any(item is None for item in types):
                continue
            families = {_family(item[0]) for item in types if item is not None}
            if len(families) > 1:
                found.append(
                    Diagnosis(
                        "join_type_mismatch",
                        "relationships",
                        "relationship/type_family",
                        "键两侧同一类型族",
                        "/".join(sorted(str(f) for f in families)),
                        "连接键两侧类型族不一致",
                        "修正 manifest 里键列的类型声明并重新通过装配期校验",
                    )
                )
    detail = (
        f"{len(joins)} joins, {len(declared)} declared key pairs, "
        f"{len(policy.physical_join_pairs)} physical key pairs"
    )
    return found, detail, soft


def _check_permissions(
    tree: exp.Select, policy: DryPolicy
) -> tuple[list[Diagnosis], str]:
    found: list[Diagnosis] = []
    tables = sorted({table.name for table in tree.find_all(exp.Table)})
    for table in tables:
        if not policy.allows(table):
            why = (
                "表被全局策略拒绝"
                if table in policy.denied_tables
                else "表不在本次运行的授权清单里"
            )
            found.append(
                Diagnosis(
                    "unauthorized_table",
                    "permissions",
                    f"table_allowlist/{table}",
                    "授权清单内的表",
                    table,
                    f"表 {table!r} {why}",
                    "改用授权清单内的表；需要访问该表时由管理员扩展授权清单",
                )
            )
    return found, f"{len(tables)} tables in statement"


def _estimate(
    tree: exp.Select,
    stats: TableStats,
    policy: DryPolicy,
) -> CostEstimate:
    tables = tuple(sorted({table.name for table in tree.find_all(exp.Table)}))
    joins = len(list(tree.find_all(exp.Join)))
    where = tree.args.get("where")
    filters = (
        sum(1 for node in where.walk() if isinstance(node, _COMPARISONS))
        if where is not None
        else 0
    )
    scanned = sum(stats.rows_of(table) for table in tables)
    scale = JOIN_FACTOR**joins * FILTER_SELECTIVITY**filters
    estimated = int(scanned * scale)
    magnitude = len(str(max(estimated, 1))) - 1
    return CostEstimate(
        tables=tables,
        scanned_rows=scanned,
        joins=joins,
        filters=filters,
        estimated_rows=estimated,
        magnitude=magnitude,
        threshold=policy.row_warning_threshold,
    )


def _short_circuit_checks(diagnosis: Diagnosis) -> tuple[DryCheck, ...]:
    """A statement that cannot be parsed cannot be checked further. The
    other four are recorded as not applicable rather than passed, which
    is what keeps a dry-plan report from claiming more than it checked."""
    return tuple(
        DryCheck(
            name,
            "failed" if name == "references" else "not_applicable",
            diagnosis.kind if name == "references" else "parse failed",
        )
        for name in CHECK_ORDER
    )


@dataclass(frozen=True)
class DryPlanner:
    """The gate, assembled once per registry. Manifest, policy, row-count
    snapshot and the ch18 relationship graph are all fixed at assembly;
    `check` receives only the statement and, on the compiled path, its
    blueprint. A gate whose rules could change between two statements
    would not be auditable."""

    manifest: Manifest
    policy: DryPolicy
    stats: TableStats
    graph: RelationshipGraph
    connector: object | None = None

    def check(self, sql: str, plan: LogicalPlan | None = None) -> DryReport:
        tree, parse_diagnosis = _parse(sql)
        if tree is None or parse_diagnosis is not None:
            assert parse_diagnosis is not None
            return DryReport(
                sql=sql,
                checks=_short_circuit_checks(parse_diagnosis),
                diagnoses=(parse_diagnosis,),
            )

        catalog = _catalog(self.manifest, self.connector)
        ref, typ, rel, perm = (
            _check_references(tree, plan, self.manifest, catalog),
            _check_types(tree, self.manifest, self.policy),
            _check_relationships(tree, self.manifest, self.graph, self.policy),
            _check_permissions(tree, self.policy),
        )
        groups = (ref, typ, rel[:2], perm)
        soft_warnings = rel[2]
        diagnoses: list[Diagnosis] = []
        checks: list[DryCheck] = []
        for name, (found, detail) in zip(CHECK_ORDER[:4], groups, strict=True):
            checks.append(
                DryCheck(
                    name,
                    "failed" if found else "passed",
                    f"{len(found)} diagnoses, {detail}" if found else detail,
                )
            )
            diagnoses.extend(found)
        estimate = _estimate(tree, self.stats, self.policy)
        checks.append(
            DryCheck(
                "cost",
                "passed",
                f"advisory: ~1e{estimate.magnitude} rows "
                f"({'warning' if estimate.warned else 'quiet'})",
            )
        )
        return DryReport(
            sql, tuple(checks), tuple(diagnoses), estimate, tuple(soft_warnings)
        )


__all__ = [
    "CHECK_ORDER",
    "COMPARABLE_KINDS",
    "DEFAULT_ALLOWED_TABLES",
    "DEFAULT_ENUM_DOMAINS",
    "DEFAULT_ROW_WARNING_THRESHOLD",
    "FILTER_SELECTIVITY",
    "JOIN_FACTOR",
    "TYPED_LITERAL_PAIRS",
    "CheckName",
    "CheckState",
    "CostEstimate",
    "Diagnosis",
    "DiagnosisKind",
    "DryCheck",
    "DryPlanner",
    "DryPolicy",
    "DryReport",
    "EnumDomain",
    "LiteralKind",
    "RuleVerdict",
    "TableStats",
]
