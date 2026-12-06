"""Cross-engine verification: run one statement on two connectors.

The judge (ch03) decides correctness; this module only supplies the three
row sets it needs. For each case the expected rows come from a golden
statement executed on the primary engine, then both connectors run the
candidate statement. An execution failure is recorded as `None`, which
the judge reports as `single_green` rather than quietly dropping the case.

Two deliberately constructed sentinels live in the case file: one whose
function the second engine cannot run, and one whose integer division
means something different on the two engines. They are mechanism probes,
not business goldens, and the chapter labels them as such. No number in
this module is an accuracy measurement.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agentdatum.connectors.base import Connector, ConnectorError
from agentdatum.judge import (
    CROSS_ENGINE_TOL,
    CrossEngineReport,
    CrossState,
    cross_engine_check,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CASES = ROOT / "fixtures" / "semantic" / "ch27_cross_cases.jsonl"


@dataclass(frozen=True)
class CrossCase:
    """One cross-engine item. `golden_sql` may spell the same caliber a
    different way; `sql` is what both connectors actually execute.
    `expect` is the state the mechanism is supposed to produce, so a
    regression in a profile or a type map shows up as a mismatch."""

    qid: str
    label: str
    sql: str
    golden_sql: str
    expect: CrossState
    note: str = ""

    @classmethod
    def from_dict(cls, record: dict[str, Any]) -> CrossCase:
        sql = str(record["sql"])
        return cls(
            qid=str(record["qid"]),
            label=str(record.get("label", "")),
            sql=sql,
            golden_sql=str(record.get("golden_sql", sql)),
            expect=record.get("expect", "both_green"),
            note=str(record.get("note", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "qid": self.qid,
            "label": self.label,
            "sql": self.sql,
            "golden_sql": self.golden_sql,
            "expect": self.expect,
            "note": self.note,
        }


def read_cases(path: Path | None = None) -> tuple[CrossCase, ...]:
    source = path or DEFAULT_CASES
    cases: list[CrossCase] = []
    with source.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                cases.append(CrossCase.from_dict(json.loads(line)))
    seen: set[str] = set()
    for case in cases:
        if case.qid in seen:
            raise ValueError(f"duplicate cross-engine qid: {case.qid}")
        seen.add(case.qid)
    return tuple(cases)


@dataclass(frozen=True)
class CaseObservation:
    qid: str
    primary_rows: tuple[tuple[object, ...], ...] | None
    secondary_rows: tuple[tuple[object, ...], ...] | None
    secondary_error: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "qid": self.qid,
            "primary_rows": None
            if self.primary_rows is None
            else len(self.primary_rows),
            "secondary_rows": (
                None if self.secondary_rows is None else len(self.secondary_rows)
            ),
            "secondary_error": self.secondary_error,
        }


def _execute(connector: Connector, sql: str) -> tuple[tuple[object, ...], ...] | None:
    """A refusal is data here. Recording the error kind, not its message,
    keeps the run file free of SQL text while preserving the reason.

    Cases carry canonical SQL, so the two capability gates in `prepare()`
    run before every execution. That is where a target-side refusal is
    decided; `execute()` itself only runs dialect-ready text."""
    try:
        return connector.execute(connector.prepare(sql)).rows
    except ConnectorError:
        return None


def _error_of(connector: Connector, sql: str) -> str:
    try:
        connector.execute(connector.prepare(sql))
    except ConnectorError as exc:
        return exc.kind
    return ""


def run_cross_engine(
    cases: Sequence[CrossCase],
    primary: Connector,
    secondary: Connector,
    *,
    tolerance: float = CROSS_ENGINE_TOL,
) -> tuple[CrossEngineReport, tuple[CaseObservation, ...]]:
    """Execute every case and hand the row sets to the judge. The golden
    statement must run on the primary engine; if it does not, the case
    file is wrong and the run stops instead of reporting a green matrix."""
    observations: dict[str, dict[str, Any]] = {}
    records: list[CaseObservation] = []
    for case in cases:
        golden = _execute(primary, case.golden_sql)
        if golden is None:
            raise ValueError(f"{case.qid}: golden statement cannot run on primary")
        primary_rows = _execute(primary, case.sql)
        secondary_rows = _execute(secondary, case.sql)
        secondary_error = (
            _error_of(secondary, case.sql) if secondary_rows is None else ""
        )
        observations[case.qid] = {
            "golden": golden,
            "primary": primary_rows,
            "secondary": secondary_rows,
        }
        records.append(
            CaseObservation(case.qid, primary_rows, secondary_rows, secondary_error)
        )
    report = cross_engine_check(observations, tolerance=tolerance)
    return report, tuple(records)


def matches_expectations(
    cases: Sequence[CrossCase], report: CrossEngineReport
) -> tuple[bool, ...]:
    by_qid = {check.qid: check.state for check in report.checks}
    return tuple(by_qid.get(case.qid) == case.expect for case in cases)


__all__ = [
    "DEFAULT_CASES",
    "CaseObservation",
    "CrossCase",
    "matches_expectations",
    "read_cases",
    "run_cross_engine",
]
