"""Result-set equivalence: judge what a query returns, not how it is written.

ch27 adds a second engine to the truth track. `equivalent` is unchanged:
it still compares row multisets with a caller-supplied tolerance. The new
`cross_engine_check` uses it three times per case — each engine against
the expected rows, and the two engines against each other — so a golden
that only one engine can run is reported as fragile rather than silently
counted as a pass.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

Reason = Literal["equal", "column_count", "row_count", "row_multiset"]


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: Reason
    detail: str = ""


# A sentinel bucket for NULL: it must differ from every real value,
# including the empty string — SQL NULL and '' are not equal.
_NULL = ("\x00null",)


def _sig_digits(tol: float) -> int:
    # tol 1e-9 keeps 9 significant digits; tol 0.5 keeps 1.
    return max(1, -int(math.floor(math.log10(tol))))


def _bucket(value: object, sig: int) -> tuple:
    """Map one cell into its bucket; same bucket means judged equal."""
    if value is None:
        return _NULL
    if isinstance(value, bool):  # bool is an int subclass; test it first
        return ("bool", value)
    if isinstance(value, (int, float, Decimal)):
        x = float(value)
        if not math.isfinite(x):
            return ("num", math.inf if x > 0 else -math.inf)
        if x == 0:
            return ("num", 0.0)
        # Relative tolerance: two sums of ~1e8 that differ only by float
        # noise share a 9-digit bucket. An absolute tolerance would fail
        # them, because float64 carries ~16 significant digits.
        exp = math.floor(math.log10(abs(x)))
        return ("num", round(x, sig - 1 - exp))
    return ("cell", value)  # str / datetime / date compare exactly


def equivalent(
    rows_a: list[tuple],
    rows_b: list[tuple],
    *,
    tol: float = 1e-9,
    col_order: bool = False,
) -> Verdict:
    """Compare two result sets as multisets of bucketed rows.

    Row order never matters: SQL results are unordered in the absence of
    ORDER BY, and even with it the claim is not part of correctness.
    col_order=False treats (a, b) and (b, a) as the same row — which
    column a query lists first carries no meaning.
    """
    if not rows_a and not rows_b:
        return Verdict(True, "equal", "both empty")
    width_a = len(rows_a[0]) if rows_a else 0
    width_b = len(rows_b[0]) if rows_b else 0
    if width_a != width_b:
        return Verdict(False, "column_count", f"{width_a} vs {width_b} columns")
    sig = _sig_digits(tol)

    def cells(row: tuple) -> tuple:
        buckets = (_bucket(v, sig) for v in row)
        return tuple(sorted(buckets)) if not col_order else tuple(buckets)

    if len(rows_a) != len(rows_b):
        return Verdict(False, "row_count", f"{len(rows_a)} vs {len(rows_b)} rows")
    if Counter(cells(r) for r in rows_a) != Counter(cells(r) for r in rows_b):
        return Verdict(False, "row_multiset", "same count, different rows")
    return Verdict(True, "equal")


CrossState = Literal[
    "both_green", "single_green", "disagreement", "both_wrong", "both_failed"
]
CROSS_STATES: tuple[CrossState, ...] = (
    "both_green",
    "single_green",
    "disagreement",
    "both_wrong",
    "both_failed",
)

# A gold row set produced by a DECIMAL column on DuckDB and stored as REAL
# on SQLite differs in the last bits. Six significant digits still resolve
# a caliber change (a missing refund, a different month) while absorbing
# that representation change. The cost is recorded in ch27: a difference
# below the sixth significant digit is no longer distinguishable.
CROSS_ENGINE_TOL = 1e-6


@dataclass(frozen=True)
class CrossCheck:
    """One statement judged on two engines. `None` means the engine could
    not execute it at all, which is a different fact from returning no
    rows."""

    qid: str
    state: CrossState
    primary: Verdict | None
    secondary: Verdict | None
    engines_match: bool
    detail: str


@dataclass(frozen=True)
class CrossEngineReport:
    checks: tuple[CrossCheck, ...]
    tolerance: float

    def counts(self) -> dict[CrossState, int]:
        result = {state: 0 for state in CROSS_STATES}
        for check in self.checks:
            result[check.state] += 1
        return result

    @property
    def stable(self) -> tuple[CrossCheck, ...]:
        return tuple(check for check in self.checks if check.state == "both_green")

    def render(self) -> str:
        lines = [
            f"[ch27] cross-engine check: {len(self.checks)} cases, "
            f"tol={self.tolerance:g}"
        ]
        for check in self.checks:
            primary = _describe(check.primary)
            secondary = _describe(check.secondary)
            lines.append(
                f"  {check.state:<13} {check.qid:<5} primary={primary:<12} "
                f"secondary={secondary:<12} {check.detail}"
            )
        counts = self.counts()
        lines.append(
            "  counts: "
            + " ".join(f"{state}={counts[state]}" for state in CROSS_STATES)
        )
        return "\n".join(lines)


def _describe(verdict: Verdict | None) -> str:
    if verdict is None:
        return "failed"
    return "ok" if verdict.ok else verdict.reason


def cross_engine_check(
    observations: Mapping[str, Mapping[str, Sequence[tuple] | None]],
    *,
    tolerance: float = CROSS_ENGINE_TOL,
) -> CrossEngineReport:
    """Judge one statement per qid on two engines against expected rows.

    `observations[qid]` carries `golden`, `primary` and `secondary`; a
    `None` value records an execution failure. This function stays pure:
    it never opens a connection, and the connector layer is responsible
    for turning an engine error into `None` before calling it. That
    separation keeps the only correctness criterion in one place (ch03).
    """
    checks: list[CrossCheck] = []
    for qid, observation in observations.items():
        golden = _rows(observation.get("golden"))
        primary = _rows(observation.get("primary"))
        secondary = _rows(observation.get("secondary"))
        if golden is None:
            raise ValueError(f"{qid}: a cross-engine case needs expected rows")
        primary_verdict = (
            equivalent(golden, primary, tol=tolerance) if primary is not None else None
        )
        secondary_verdict = (
            equivalent(golden, secondary, tol=tolerance)
            if secondary is not None
            else None
        )
        engines_match = (
            primary is not None
            and secondary is not None
            and equivalent(primary, secondary, tol=tolerance).ok
        )
        if primary_verdict is None and secondary_verdict is None:
            state: CrossState = "both_failed"
        elif primary_verdict is None or secondary_verdict is None:
            state = "single_green"
        elif not engines_match:
            state = "disagreement"
        elif not primary_verdict.ok or not secondary_verdict.ok:
            state = "both_wrong"
        else:
            state = "both_green"
        detail = (
            f"rows={len(golden)}/{_row_count(primary)}/{_row_count(secondary)} "
            f"engines_match={str(engines_match).lower()}"
        )
        checks.append(
            CrossCheck(
                qid, state, primary_verdict, secondary_verdict, engines_match, detail
            )
        )
    return CrossEngineReport(tuple(checks), tolerance)


def _rows(value: Sequence[tuple] | None) -> list[tuple] | None:
    return None if value is None else list(value)


def _row_count(value: Sequence[tuple] | None) -> str:
    return "fail" if value is None else str(len(value))


__all__ = [
    "CROSS_ENGINE_TOL",
    "CROSS_STATES",
    "CrossCheck",
    "CrossEngineReport",
    "CrossState",
    "Verdict",
    "cross_engine_check",
    "equivalent",
]
