"""The output contract: three checks between a statement and execution.

Generation is deterministic, but a statement can still be altered after
it leaves the generator — by a model rewriting a raw query, by a plugin,
or by a dialect conversion that silently changed a function. These checks
ask three separate questions in a fixed order: is it one readable SELECT,
does every name it mentions exist, and (for compiled output) does its
shape still match the blueprint.

The third check is deliberately structural. It catches an extra join or
a missing predicate; it cannot certify that a rewritten subquery is
semantically equivalent. Saying so in the report keeps the guarantee from
being overstated — an output contract that claims more than it checks is
worse than no contract.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import sqlglot
from sqlglot import exp

from agentdatum.semantic import sql as sqlfront
from agentdatum.semantic.model import Manifest
from agentdatum.semantic.plan import LogicalPlan
from agentdatum.semantic.sqlgen import build_select

CheckName = Literal["parse_valid", "refs_exist", "plan_equivalent"]
CheckState = Literal["passed", "failed", "not_applicable"]
ViolationKind = Literal[
    "parse_invalid",
    "not_a_select",
    "write_statement",
    "multiple_statements",
    "unknown_table",
    "unknown_column",
    "unknown_function",
    "plan_mismatch",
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


@dataclass(frozen=True)
class Violation:
    """A classified refusal. Callers branch on `kind`, never on the
    wording of `message`."""

    kind: ViolationKind
    check: CheckName
    message: str
    hint: str


@dataclass(frozen=True)
class CheckResult:
    check: CheckName
    state: CheckState
    detail: str


@dataclass(frozen=True)
class OutputReport:
    """One audited statement. `ok` means every applicable check passed;
    a raw path has no blueprint to compare against, and the report says
    so instead of pretending the third check ran."""

    sql: str
    checks: tuple[CheckResult, ...]
    violations: tuple[Violation, ...]

    @property
    def ok(self) -> bool:
        return all(result.state != "failed" for result in self.checks)

    def render(self) -> str:
        lines = [f"output contract: {'PASS' if self.ok else 'FAIL'}"]
        lines.extend(f"  {r.check:16} {r.state:14} {r.detail}" for r in self.checks)
        for violation in self.violations:
            lines.append(f"  ! {violation.kind}: {violation.message}")
            lines.append(f"    fix: {violation.hint}")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "checks": [
                {"check": r.check, "state": r.state, "detail": r.detail}
                for r in self.checks
            ],
            "violations": [
                {
                    "kind": v.kind,
                    "check": v.check,
                    "message": v.message,
                    "hint": v.hint,
                }
                for v in self.violations
            ],
        }


def _readable_select(sql: str) -> tuple[exp.Select | None, Violation | None]:
    """A single read-only SELECT, or a classified reason why not. Parsing
    the whole text (not just the first statement) is what makes a trailing
    `; DROP TABLE` visible."""
    try:
        statements = sqlglot_parse(sql)
    except sqlfront.SqlglotError as exc:
        return None, Violation("parse_invalid", "parse_valid", exc.message, exc.fix)
    if len(statements) != 1:
        return None, Violation(
            "multiple_statements",
            "parse_valid",
            f"输出含 {len(statements)} 条语句",
            "输出契约要求单条 SELECT",
        )
    tree = statements[0]
    for node in tree.walk():
        if isinstance(node, _WRITE_NODES):
            return None, Violation(
                "write_statement",
                "parse_valid",
                f"输出含写操作 {type(node).__name__}",
                "输出契约只接受只读 SELECT",
            )
    if not isinstance(tree, exp.Select):
        return None, Violation(
            "not_a_select",
            "parse_valid",
            f"根节点是 {type(tree).__name__}，不是 SELECT",
            "提交单条 SELECT 语句",
        )
    return tree, None


def sqlglot_parse(sql: str) -> tuple[exp.Expression, ...]:
    """The whole text, not `parse_one`: a second statement separated by a
    semicolon must be seen even when the first one is perfectly legal.

    A backquoted identifier (`` `Charter School (Y/N)` ``) parses under
    the MySQL reading of the quote and fails under DuckDB's, while the
    DuckDB engine itself accepts it — the parser must not be stricter
    than the engine it gates for. One retry under the backquote dialect
    closes that gap without loosening the default for anyone else."""
    try:
        parsed = sqlglot.parse(sql, read=sqlfront.DEFAULT_DIALECT)
    except (sqlglot.errors.ParseError, ValueError, TypeError) as exc:
        try:
            parsed = sqlglot.parse(sql, read="mysql")
        except (sqlglot.errors.ParseError, ValueError, TypeError):
            raise sqlfront.SqlglotError(
                "parse_invalid",
                f"SQL 无法解析：{exc}",
                "检查语法与括号配对",
            ) from exc
        return tuple(node for node in parsed if node is not None)
    return tuple(node for node in parsed if node is not None)


def _known_names(
    manifest: Manifest, connector: object | None
) -> tuple[set[str], dict[str, set[str]]]:
    """Names the contract and the physical catalog jointly recognise. A
    physical column is included so a generated statement that reads a
    real but undeclared column is not waved through by the manifest
    alone, nor rejected when the engine genuinely has it."""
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
    return tables, columns


def _check_refs(
    tree: exp.Select, tables: set[str], columns: dict[str, set[str]]
) -> list[Violation]:
    found: list[Violation] = []
    for table in tree.find_all(exp.Table):
        if table.name not in tables:
            found.append(
                Violation(
                    "unknown_table",
                    "refs_exist",
                    f"表 {table.name!r} 不在契约与物理目录中",
                    "改用契约内已声明的模型或物理表",
                )
            )
    for function in tree.find_all(exp.Anonymous):
        # A function the canonical dialect does not know is how another
        # engine's vocabulary reaches a raw query. Letting it through
        # would make the parse check a false assurance (F5).
        found.append(
            Violation(
                "unknown_function",
                "refs_exist",
                f"函数 {function.name!r} 不在规范 SQL 的函数表内",
                "改用规范方言的函数，或由编译路径生成语句",
            )
        )
    for column in tree.find_all(exp.Column):
        owner = column.table
        if not owner:
            # An output alias in ORDER BY is legal and was checked against
            # the projection list at compile time.
            continue
        known = columns.get(owner)
        if known is None:
            found.append(
                Violation(
                    "unknown_column",
                    "refs_exist",
                    f"列限定名 {owner!r} 没有对应的表别名",
                    "检查 FROM / JOIN 的别名与列限定是否一致",
                )
            )
        elif column.name not in known:
            found.append(
                Violation(
                    "unknown_column",
                    "refs_exist",
                    f"列 {owner}.{column.name} 不在契约与物理目录中",
                    "改用契约内已声明的列",
                )
            )
    return found


def structural_signature(tree: exp.Select) -> tuple[object, ...]:
    """Counts and addresses, not text. This is what makes the check
    insensitive to quoting, whitespace and dialect spelling while still
    noticing a join or predicate that appeared or disappeared."""
    where = tree.args.get("where")
    group = tree.args.get("group")
    order = tree.args.get("order")
    limit = tree.args.get("limit")
    return (
        len(tree.expressions),
        tuple(sorted(table.alias_or_name for table in tree.find_all(exp.Table))),
        len(list(tree.find_all(exp.Join))),
        where is not None,
        len(group.expressions) if group is not None else 0,
        len(order.expressions) if order is not None else 0,
        limit.expression.sql() if limit is not None and limit.expression else None,
    )


def check_output(
    sql: str,
    manifest: Manifest,
    plan: LogicalPlan | None = None,
    *,
    connector: object | None = None,
) -> OutputReport:
    """Three checks in a fixed order. The raw path passes the first two;
    `plan_equivalent` is reported as not applicable rather than being
    silently skipped or faked with a weaker comparison."""
    tree, parse_violation = _readable_select(sql)
    if tree is None or parse_violation is not None:
        assert parse_violation is not None
        return OutputReport(
            sql=sql,
            checks=(
                CheckResult("parse_valid", "failed", parse_violation.kind),
                CheckResult("refs_exist", "not_applicable", "parse failed"),
                CheckResult("plan_equivalent", "not_applicable", "parse failed"),
            ),
            violations=(parse_violation,),
        )

    tables, columns = _known_names(manifest, connector)
    ref_violations = _check_refs(tree, tables, columns)
    checks: list[CheckResult] = [
        CheckResult("parse_valid", "passed", "single read-only SELECT"),
        CheckResult(
            "refs_exist",
            "failed" if ref_violations else "passed",
            f"{len(list(tree.find_all(exp.Column)))} column references",
        ),
    ]
    violations = list(ref_violations)

    if plan is None:
        checks.append(
            CheckResult("plan_equivalent", "not_applicable", "raw path has no plan")
        )
    elif ref_violations:
        # Comparing a shape whose names do not exist would report a second,
        # less useful failure; the first check owns that diagnosis.
        checks.append(
            CheckResult("plan_equivalent", "not_applicable", "refs_exist failed")
        )
    else:
        expected = structural_signature(build_select(plan, manifest))
        actual = structural_signature(tree)
        if expected == actual:
            checks.append(
                CheckResult("plan_equivalent", "passed", "structure matches plan")
            )
        else:
            checks.append(CheckResult("plan_equivalent", "failed", "structure differs"))
            violations.append(
                Violation(
                    "plan_mismatch",
                    "plan_equivalent",
                    "SQL 结构与逻辑计划不一致",
                    "检查是否多出连接、缺少过滤或改变了输出列",
                )
            )
    return OutputReport(sql, tuple(checks), tuple(violations))


__all__ = [
    "CheckName",
    "CheckResult",
    "OutputReport",
    "Violation",
    "ViolationKind",
    "check_output",
    "structural_signature",
]
