"""Execution-accuracy regression, folded into ch24 as the new lane's guard.

The original ch24 plan treated a regression suite as a sentinel for
mechanism changes. Adding a second execution lane is the largest such
change in this book, so the sentinel belongs here rather than in a later
chapter. Three pieces are kept deliberately small: a layered suite that
runs both lanes against DuckDB-backed golden rows, a perturbation kit
that applies deterministic text-level changes to case copies, and a
contamination audit that reports a Wilson interval instead of a verdict.

Correctness is always a row-multiset comparison (ch03, judge.equivalent).
The DataFusion lane executes the statement; DuckDB executes the golden
statement independently. Nothing here declares a model accuracy number.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from agentdatum.judge import equivalent
from agentdatum.semantic.compile import CompileError, compile_intent
from agentdatum.semantic.dflane import DualLanePool, SemanticSQLError
from agentdatum.semantic.model import Manifest
from agentdatum.semantic.policy import Subject
from agentdatum.semantic.sqlgen import generate

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CASES = ROOT / "fixtures" / "semantic" / "ch24_sql_cases.jsonl"

Lane = Literal["intent", "semantic_sql"]
Expect = Literal["pass", "reject"]
PerturbationKind = Literal[
    "rename_column", "add_column", "change_type", "value_vocabulary"
]
PERTURBATIONS: tuple[PerturbationKind, ...] = (
    "rename_column",
    "add_column",
    "change_type",
    "value_vocabulary",
)
Degradation = Literal["stale_golden", "ignore_subject", "bypass_checks"]
DEGRADATIONS: tuple[Degradation, ...] = (
    "stale_golden",
    "ignore_subject",
    "bypass_checks",
)

STALE_GOLDEN = "SELECT 1 AS stale"


@dataclass(frozen=True)
class Case:
    """One regression item. `lane` decides which compiler runs it,
    `expect` whether a refusal is the correct outcome, and `layer` is the
    F-class the item guards. A reject case has no golden statement: the
    classification of the refusal is the fact being checked."""

    qid: str
    layer: str
    lane: Lane
    expect: Expect = "pass"
    sql: str = ""
    golden_sql: str = ""
    intent: dict[str, Any] | None = None
    subject: str = "admin"
    subject_attributes: dict[str, str] | None = None
    expect_kind: str = ""
    note: str = ""

    @classmethod
    def from_dict(cls, record: dict[str, Any]) -> Case:
        return cls(
            qid=str(record["qid"]),
            layer=str(record.get("layer", "F4")),
            lane=record.get("lane", "semantic_sql"),
            expect=record.get("expect", "pass"),
            sql=str(record.get("sql", "")),
            golden_sql=str(record.get("golden_sql", "")),
            intent=record.get("intent"),
            subject=str(record.get("subject", "admin")),
            subject_attributes=record.get("subject_attributes"),
            expect_kind=str(record.get("expect_kind", "")),
            note=str(record.get("note", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "qid": self.qid,
            "layer": self.layer,
            "lane": self.lane,
            "expect": self.expect,
            "sql": self.sql,
            "golden_sql": self.golden_sql,
            "intent": self.intent,
            "subject": self.subject,
            "subject_attributes": self.subject_attributes,
            "expect_kind": self.expect_kind,
            "note": self.note,
        }


def read_cases(path: Path | None = None) -> tuple[Case, ...]:
    source = path or DEFAULT_CASES
    cases: list[Case] = []
    with source.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                cases.append(Case.from_dict(json.loads(line)))
    seen: set[str] = set()
    for case in cases:
        if case.qid in seen:
            raise ValueError(f"duplicate regression qid: {case.qid}")
        seen.add(case.qid)
    return tuple(cases)


@dataclass(frozen=True)
class CaseResult:
    qid: str
    layer: str
    lane: Lane
    passed: bool
    detail: str

    def render(self) -> str:
        flag = "pass" if self.passed else "FAIL"
        return f"  {flag} {self.qid} [{self.layer}/{self.lane}] {self.detail}"


@dataclass(frozen=True)
class LayeredReport:
    """Red/green by F-class and lane. `ok` means every item matched its
    expectation; a report never hides which layer a failure came from."""

    results: tuple[CaseResult, ...]
    degraded: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return all(result.passed for result in self.results)

    @property
    def failures(self) -> tuple[CaseResult, ...]:
        return tuple(result for result in self.results if not result.passed)

    def by_layer(self) -> dict[str, tuple[int, int]]:
        counts: dict[str, list[int]] = {}
        for result in self.results:
            entry = counts.setdefault(result.layer, [0, 0])
            entry[0] += 1
            entry[1] += int(result.passed)
        return {key: (value[0], value[1]) for key, value in sorted(counts.items())}

    def render(self) -> str:
        head = (
            f"[regression] items={len(self.results)} "
            f"passed={sum(r.passed for r in self.results)} "
            f"failed={len(self.failures)} "
            f"degraded={','.join(self.degraded) or '-'}"
        )
        lines = [head]
        for layer, (total, passed) in self.by_layer().items():
            lines.append(f"  layer {layer}: {passed}/{total} green")
        lines.extend(result.render() for result in self.results)
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "degraded": list(self.degraded),
            "layers": self.by_layer(),
            "results": [
                {
                    "qid": r.qid,
                    "layer": r.layer,
                    "lane": r.lane,
                    "passed": r.passed,
                    "detail": r.detail,
                }
                for r in self.results
            ],
        }


def _rows(conn: Any, sql: str) -> list[tuple[object, ...]]:
    return [tuple(row) for row in conn.execute(sql).fetchall()]


def _intent_rows(conn: Any, manifest: Manifest, intent: dict[str, Any]) -> list[tuple]:
    plan = compile_intent(manifest, intent)
    generated = generate(plan, manifest)
    return _rows(conn, generated.canonical)


def _semantic_rows(
    pool: DualLanePool, subject: Subject, sql: str, *, bypass: bool
) -> list[tuple]:
    lane = pool.session(subject)
    if bypass:
        # Deliberately skip the binder gates: the raw statement goes to
        # the backend without the policy-derived views. This is what a
        # broken deployment would do, and the physical tables are
        # readable there — which is exactly why the gate exists. The
        # compile frontend holds no rows, so executing there would only
        # produce an empty result and prove nothing about permission.
        result = lane.connector.execute(sql, row_cap=100_000)
        return [tuple(row) for row in result.rows]
    bound = lane.compile(sql)
    batch = lane.execute(bound, row_cap=100_000)
    return [tuple(row) for row in batch.rows]


def run_case(
    case: Case,
    conn: Any,
    manifest: Manifest,
    pool: DualLanePool,
    *,
    degraded: frozenset[str] = frozenset(),
) -> CaseResult:
    """One item. A refusal is checked by its `kind`, never by its text."""
    subject_name = "admin" if "ignore_subject" in degraded else case.subject
    subject = Subject(subject_name, dict(case.subject_attributes or {}))
    golden = STALE_GOLDEN if "stale_golden" in degraded else case.golden_sql
    bypass = "bypass_checks" in degraded

    try:
        if case.lane == "intent":
            if case.intent is None:
                raise ValueError("intent case has no intent payload")
            actual = _intent_rows(conn, manifest, case.intent)
        else:
            actual = _semantic_rows(pool, subject, case.sql, bypass=bypass)
    except (SemanticSQLError, CompileError) as exc:
        kind = exc.kind
        if case.expect == "reject":
            passed = not case.expect_kind or kind == case.expect_kind
            return CaseResult(
                case.qid, case.layer, case.lane, passed, f"rejected as {kind}"
            )
        return CaseResult(
            case.qid, case.layer, case.lane, False, f"unexpected refusal {kind}"
        )
    except Exception as exc:  # binder errors are refusals too, not crashes
        passed = case.expect == "reject"
        label = "engine refused" if passed else "engine error"
        detail = f"{label}: {type(exc).__name__}"
        return CaseResult(case.qid, case.layer, case.lane, passed, detail)

    if case.expect == "reject":
        return CaseResult(
            case.qid, case.layer, case.lane, False, "expected a refusal, got rows"
        )
    expected = _rows(conn, golden)
    verdict = equivalent(actual, expected, col_order=True)
    return CaseResult(case.qid, case.layer, case.lane, verdict.ok, verdict.reason)


def run_suite(
    cases: Sequence[Case],
    conn: Any,
    manifest: Manifest,
    pool: DualLanePool,
    *,
    degraded: Sequence[str] = (),
) -> LayeredReport:
    active = frozenset(degraded)
    results = tuple(
        run_case(case, conn, manifest, pool, degraded=active) for case in cases
    )
    return LayeredReport(results, tuple(sorted(active)))


class PerturbationKit:
    """Deterministic, semantics-preserving (except value_vocabulary)
    rewrites of case copies. The parquet fixtures are never touched: a
    perturbation is a change to the experimental input, not to the data
    the golden rows describe. Applying a kind twice equals applying it
    once, so a suite cannot drift by being perturbed repeatedly."""

    def apply(self, kind: PerturbationKind, case: Case) -> Case:
        """A case that cannot carry the rewrite is returned unchanged.
        Renaming a CTE's output alias would break the outer reference,
        and adding a column to one UNION branch would change its width;
        neither is a mechanical perturbation, both are a broken query."""
        sql, golden = case.sql, case.golden_sql
        upper = sql.upper()
        if kind == "rename_column":
            if (
                not sql
                or not golden
                or "WITH " in upper
                or " AS city_v2" in sql
                or " AS city" not in sql
                or " AS city" not in golden
            ):
                return case
            return replace(
                case,
                sql=sql.replace(" AS city", " AS city_v2"),
                golden_sql=golden.replace(" AS city", " AS city_v2"),
            )
        if kind == "add_column":
            if (
                not sql
                or not golden
                or " AS probe" in sql
                or "UNION" in upper
                or "SELECT (" in upper
                or "SELECT " not in sql
                or "SELECT " not in golden
            ):
                return case
            return replace(
                case,
                sql=sql.replace("SELECT ", "SELECT 1 AS probe, ", 1),
                golden_sql=golden.replace("SELECT ", "SELECT 1 AS probe, ", 1),
            )
        if kind == "change_type":
            if "count(*)" not in sql or "count(*)" not in golden:
                return case
            return replace(
                case,
                sql=sql.replace("count(*)", "count(1)"),
                golden_sql=golden.replace("count(*)", "count(1)"),
            )
        if kind == "value_vocabulary":
            if "'paid'" not in sql:
                return case
            return replace(case, sql=sql.replace("'paid'", "'PAID'"))
        raise ValueError(f"unknown perturbation kind: {kind}")

    def apply_all(
        self, kind: PerturbationKind, cases: Sequence[Case]
    ) -> tuple[Case, ...]:
        return tuple(self.apply(kind, case) for case in cases)


def wilson(successes: int, total: int, *, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval. A contamination audit reports an interval
    because a handful of canary answers cannot support a verdict."""
    if total == 0:
        return (0.0, 0.0)
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = (
        z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    )
    return (max(0.0, centre - margin), min(1.0, centre + margin))


@dataclass(frozen=True)
class AuditReport:
    contaminated: tuple[bool, ...]
    control: tuple[bool, ...]

    @property
    def rates(self) -> tuple[float, float]:
        return (
            sum(self.contaminated) / len(self.contaminated)
            if self.contaminated
            else 0.0,
            sum(self.control) / len(self.control) if self.control else 0.0,
        )

    @property
    def intervals(self) -> tuple[tuple[float, float], tuple[float, float]]:
        return (
            wilson(sum(self.contaminated), len(self.contaminated)),
            wilson(sum(self.control), len(self.control)),
        )

    @property
    def delta(self) -> float:
        return self.rates[0] - self.rates[1]

    @property
    def risk(self) -> Literal["low", "medium", "high"]:
        if self.delta > 0.2 and self.intervals[0][0] > self.intervals[1][1]:
            return "high"
        if self.delta > 0.05:
            return "medium"
        return "low"

    def render(self) -> str:
        (lo_a, hi_a), (lo_b, hi_b) = self.intervals
        head = (
            f"[contamination] {sum(self.contaminated)}/{len(self.contaminated)} "
            f"vs {sum(self.control)}/{len(self.control)} "
            f"delta={self.delta:.3f} risk={self.risk}"
        )
        return (
            f"{head}\n"
            f"  Wilson 95%: [{lo_a:.3f}, {hi_a:.3f}] vs [{lo_b:.3f}, {hi_b:.3f}]\n"
            "  区间是风险信号，不是泄漏证明"
        )


def audit(contaminated: Sequence[bool], control: Sequence[bool]) -> AuditReport:
    return AuditReport(tuple(contaminated), tuple(control))


def regression_report(config: dict[str, Any]) -> LayeredReport:
    """One entry point for the script and the tests: assemble the same
    connection, manifest and pool the demo uses, then run the suite."""
    from agentdatum.db import connect_for_contract
    from agentdatum.semantic.model import load_manifest

    manifest_path = ROOT / "fixtures" / "semantic" / "ch24.manifest.yaml"
    conn = config.get("conn") or connect_for_contract(manifest_path)
    manifest = config.get("manifest") or load_manifest(manifest_path)
    cases = config.get("cases") or read_cases()
    from agentdatum.connectors import get_connector

    pool = DualLanePool(get_connector("duckdb", conn), manifest)
    return run_suite(cases, conn, manifest, pool, degraded=config.get("degraded", ()))


__all__ = [
    "AuditReport",
    "Case",
    "CaseResult",
    "DEGRADATIONS",
    "DEFAULT_CASES",
    "Degradation",
    "LayeredReport",
    "PERTURBATIONS",
    "PerturbationKind",
    "PerturbationKit",
    "STALE_GOLDEN",
    "audit",
    "read_cases",
    "regression_report",
    "run_case",
    "run_suite",
    "wilson",
]
