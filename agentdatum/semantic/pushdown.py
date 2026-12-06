"""The rendering half of the one execution exit.

DataFusion binds, plans and unparses; it never executes. This module
takes the bound LogicalPlan to the engine's Unparser and applies the two
adaptations the Unparser cannot do itself. Registered scan names are
mapped back to physical tables — the map is a declaration from the
catalog, and a name missing from it is a refusal rather than a guess.
The postgres-shaped intermediate is re-rendered for the connector's
dialect through the same sqlglot the intent lane uses, so quoting,
casts and division keep one spelling discipline across both lanes.

The live target is whichever `Connector` the factory supplied; its
`dialect` decides the rendering. Both `duckdb` and `sqlite` have
registered connectors and execute here; `clickhouse` stays a rendering
target with a frozen golden text and no registered connector. The
regression suite checks both layers — frozen text for drift, and the
live connector's row multiset against a golden statement for meaning.
Text equality alone could certify a statement whose translation changed
what it computes.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import sqlglot
from datafusion.unparser import Dialect, Unparser
from sqlglot import exp
from sqlglot.errors import ParseError

from agentdatum.judge import equivalent
from agentdatum.semantic import sql as sqlfront
from agentdatum.semantic.dflane import SemanticSQLError, normalize_plan
from agentdatum.semantic.dfview import sql_identifier
from agentdatum.semantic.policy import Subject
from agentdatum.semantic.truth import rows_of

if TYPE_CHECKING:
    import duckdb
    from datafusion.plan import LogicalPlan

    from agentdatum.semantic.dflane import DualLanePool

TargetDialect = Literal["duckdb", "clickhouse", "sqlite"]
TARGET_DIALECTS: tuple[str, ...] = ("duckdb", "clickhouse", "sqlite")

# The Unparser speaks one dialect per instance, and `duckdb` is the wrong
# one here even though DuckDB is this book's truth track: it renders
# DataFusion's division as `//`, which is integer division, and a
# roundtrip through sqlglot then returns different rows. `postgres`
# emits `/`, quotes every identifier and spells ANSI types, all of which
# the postgres reader translates faithfully.
BASE_DIALECT = "postgres"

# A contract-generated shell keeps the name the manifest gave it, so the
# map is deterministic. An engine-assigned id or a stray name is not a
# scan this session can attribute and must not be handed to the backend.
_SCAN_NAME = re.compile(r"^__physical_\w+$")

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CASES = ROOT / "fixtures" / "semantic" / "ch24_pushdown_cases.jsonl"


class PushdownError(Exception):
    """A classified refusal from the pushdown export. Callers branch on
    `kind`; parsing the message would couple them to wording."""

    def __init__(self, kind: str, message: str, fix: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.fix = fix


@dataclass(frozen=True)
class PushdownSQL:
    """One exported statement and the facts needed to audit it.
    `base_sql` is the postgres-shaped intermediate the Unparser produced;
    `sql` is what the target engine receives; `mapped_tables` records
    every id-to-name substitution so an auditor sees which storage the
    statement addresses without rebuilding the catalog."""

    base_sql: str
    sql: str
    base_dialect: str
    dialect: str
    mapped_tables: tuple[tuple[str, str], ...]
    plan_signature: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_sql": self.base_sql,
            "sql": self.sql,
            "base_dialect": self.base_dialect,
            "dialect": self.dialect,
            "mapped_tables": [list(pair) for pair in self.mapped_tables],
            "plan_signature": self.plan_signature,
        }


def to_target_sql(
    plan: LogicalPlan,
    tables: Mapping[str, str],
    *,
    dialect: str = "duckdb",
) -> PushdownSQL:
    """Translate one bound plan into the target dialect. An id the plan
    scans but the map does not know is a refusal: storage the session
    cannot attribute is storage the statement must not address."""
    if dialect not in TARGET_DIALECTS:
        raise PushdownError(
            "unsupported_dialect",
            f"目标方言 {dialect!r} 不在下推出口的支持列表",
            f"从 {', '.join(TARGET_DIALECTS)} 中选择",
        )
    try:
        base_sql = Unparser(Dialect.postgres()).with_pretty(True).plan_to_sql(plan)
    except Exception as exc:
        raise PushdownError(
            "unparse_failed",
            f"计划无法回写为 {BASE_DIALECT} SQL：{exc}",
            "检查计划是否包含 Unparser 不支持的节点",
        ) from exc
    try:
        tree = sqlglot.parse_one(base_sql, read=BASE_DIALECT)
    except ParseError as exc:
        raise PushdownError(
            "unparse_failed",
            f"Unparser 输出无法按 {BASE_DIALECT} 解析：{exc}",
            "方言适配缺陷，需要人工检查中间 SQL",
        ) from exc
    mapped: list[tuple[str, str]] = []
    for table in tree.find_all(exp.Table):
        name = table.name or ""
        if not _SCAN_NAME.match(name):
            continue
        if name not in tables:
            raise PushdownError(
                "unknown_scan_table",
                f"计划扫描的表 {name!r} 不在会话的物理表映射内",
                "拒绝导出：无法归属的存储不应被语句触及",
            )
        if not any(scan == name for scan, _ in mapped):
            mapped.append((name, tables[name]))
        table.set("this", sql_identifier(tables[name]))
    try:
        sql = tree.sql(dialect=dialect)
    except Exception as exc:
        raise PushdownError(
            "transpile_failed",
            f"从 {BASE_DIALECT} 转译到 {dialect!r} 失败：{exc}",
            "检查目标方言是否支持该表达式",
        ) from exc
    signature = hashlib.sha256(
        normalize_plan(plan.display_indent()).encode("utf-8")
    ).hexdigest()[:16]
    return PushdownSQL(
        base_sql=base_sql,
        sql=sql,
        base_dialect=BASE_DIALECT,
        dialect=dialect,
        mapped_tables=tuple(mapped),
        plan_signature=signature,
    )


def roundtrip_rows(
    sql: str, conn: duckdb.DuckDBPyConnection, *, source: str = "clickhouse"
) -> tuple[tuple[object, ...], ...]:
    """A cross-dialect second opinion for a rendering-only target.

    The live `duckdb` rendering goes straight to the backend; a
    ClickHouse rendering has no connection here, so it is transpiled
    back to DuckDB before its rows are compared. This is a check on the
    translation, not the production execution path.
    """
    if source == "duckdb":
        return rows_of(conn, sql)
    return rows_of(conn, sqlfront.transpile(sql, "duckdb", source=source))


@dataclass(frozen=True)
class PushdownCase:
    """One regression item for the execution exit. `golden_sql` states
    the rows the subject is entitled to see on physical storage; it
    carries the policy predicates inline for subjects that have them,
    because the golden track runs on the backend where no views exist.
    `expected_clickhouse` freezes a rendering target — a property of
    the pinned datafusion and sqlglot versions, moved only by
    re-recording. The live backend renders its own dialect instead."""

    qid: str
    subject: str
    sql: str
    golden_sql: str
    expected_clickhouse: str = ""
    subject_attributes: dict[str, str] | None = None
    note: str = ""

    @classmethod
    def from_dict(cls, record: dict[str, Any]) -> PushdownCase:
        return cls(
            qid=str(record["qid"]),
            subject=str(record.get("subject", "admin")),
            sql=str(record["sql"]),
            golden_sql=str(record["golden_sql"]),
            expected_clickhouse=str(record.get("expected_clickhouse", "")),
            subject_attributes=record.get("subject_attributes"),
            note=str(record.get("note", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "qid": self.qid,
            "subject": self.subject,
            "subject_attributes": self.subject_attributes,
            "sql": self.sql,
            "golden_sql": self.golden_sql,
            "expected_clickhouse": self.expected_clickhouse,
            "note": self.note,
        }


def read_pushdown_cases(path: Path | None = None) -> tuple[PushdownCase, ...]:
    source = path or DEFAULT_CASES
    cases: list[PushdownCase] = []
    with source.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                cases.append(PushdownCase.from_dict(json.loads(line)))
    seen: set[str] = set()
    for case in cases:
        if case.qid in seen:
            raise ValueError(f"duplicate pushdown qid: {case.qid}")
        seen.add(case.qid)
    return tuple(cases)


@dataclass(frozen=True)
class PushdownResult:
    """`golden_ok` is the frozen ClickHouse rendering; `roundtrip_ok`
    is the live backend's row multiset against the golden statement.
    A drift in text is a finding even when the rows still match."""

    qid: str
    golden_ok: bool
    roundtrip_ok: bool
    detail: str

    @property
    def passed(self) -> bool:
        return self.golden_ok and self.roundtrip_ok

    def render(self) -> str:
        flag = "pass" if self.passed else "FAIL"
        return (
            f"  {flag} {self.qid} text={self.golden_ok!s:5} "
            f"rows={self.roundtrip_ok!s:5} {self.detail}"
        )


@dataclass(frozen=True)
class PushdownReport:
    """Text layer and row layer, both visible. A rendering drift is a
    finding even when the rows still match: the frozen text is what a
    deployment diffed against when it approved the pipeline."""

    results: tuple[PushdownResult, ...]

    @property
    def ok(self) -> bool:
        return all(result.passed for result in self.results)

    @property
    def failures(self) -> tuple[PushdownResult, ...]:
        return tuple(result for result in self.results if not result.passed)

    def render(self) -> str:
        head = (
            f"[pushdown] items={len(self.results)} "
            f"passed={sum(r.passed for r in self.results)} "
            f"failed={len(self.failures)}"
        )
        return "\n".join([head, *(result.render() for result in self.results)])

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "results": [
                {
                    "qid": r.qid,
                    "golden_ok": r.golden_ok,
                    "roundtrip_ok": r.roundtrip_ok,
                    "passed": r.passed,
                    "detail": r.detail,
                }
                for r in self.results
            ],
        }


def run_pushdown_case(
    case: PushdownCase, pool: DualLanePool, conn: duckdb.DuckDBPyConnection
) -> PushdownResult:
    """Two layers, two kinds of evidence. The text layer freezes a
    rendering target for drift; the row layer runs the live backend
    and asks whether the statement still computes the golden rows."""
    subject = Subject(case.subject, dict(case.subject_attributes or {}))
    lane = pool.session(subject)
    try:
        exported = lane.pushdown(case.sql)
    except (PushdownError, SemanticSQLError) as exc:
        kind = getattr(exc, "kind", type(exc).__name__)
        return PushdownResult(case.qid, False, False, f"refused as {kind}")
    golden_ok = exported.sql == case.expected_clickhouse
    expected = rows_of(conn, case.golden_sql)
    try:
        # The suite compares whole result sets, so the demo's default row
        # cap must not truncate the evidence. +1 keeps `truncated` false.
        _, batch = lane.run(case.sql, row_cap=len(expected) + 1)
        actual = batch.rows
    except Exception as exc:  # an engine refusal is a finding, not a crash
        return PushdownResult(
            case.qid, golden_ok, False, f"backend {type(exc).__name__}"
        )
    verdict = equivalent(list(actual), list(expected), col_order=True)
    detail = f"{len(exported.mapped_tables)} tables mapped, {len(expected)} golden rows"
    if not golden_ok:
        detail = "rendered text drifted from the frozen golden"
    elif not verdict.ok:
        detail = f"row comparison {verdict.reason}"
    return PushdownResult(case.qid, golden_ok, verdict.ok, detail)


def run_pushdown_suite(
    cases: Sequence[PushdownCase],
    pool: DualLanePool,
    conn: duckdb.DuckDBPyConnection,
) -> PushdownReport:
    return PushdownReport(tuple(run_pushdown_case(case, pool, conn) for case in cases))


__all__ = [
    "BASE_DIALECT",
    "DEFAULT_CASES",
    "PushdownCase",
    "PushdownError",
    "PushdownReport",
    "PushdownResult",
    "PushdownSQL",
    "TARGET_DIALECTS",
    "read_pushdown_cases",
    "roundtrip_rows",
    "run_pushdown_case",
    "run_pushdown_suite",
    "to_target_sql",
]
