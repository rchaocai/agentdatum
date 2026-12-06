"""Semantic CI: validate the contract, then prove the suite still agrees.

A contract change is a code change. It gets the same two layers of
friction: a local subset run before the commit and a full nightly run.
The gates below are ordered so a cheap refusal happens before an
expensive one, and so no gate can be skipped by a change that looks
small:

  validation  merged references, policies, index labels
  diff        additive / modification / breaking, with file paths
  review      every breaking change needs an explicit business sign-off
  regression  the selected suite items run against execution truth

The last gate uses ch24's `run_suite` unchanged. When a caliber changes,
the old golden statement is no longer an independent description of the
right answer; a human rewrites it and records a sign-off. CI checks that
the rewritten golden and the new contract agree — it cannot check that
the new caliber is what the business wanted, which is why `Signoff` is a
separate input rather than a flag derived from a green run.

`mode="nightly"` selects the whole suite regardless of impact. It is a
budget decision, not a different judgement: subset runs are seconds,
full runs are minutes, and the cost curve has to be managed the same way
the ch08 tool budget is.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from agentdatum.face import ToolFaceReport
from agentdatum.regression import Case, LayeredReport, run_suite
from agentdatum.semantic.dflane import DualLanePool
from agentdatum.semantic.diff import (
    AffectedSet,
    Change,
    RegressionIndex,
    diff_manifest,
    impact_analysis,
)
from agentdatum.semantic.layout import verified_query_ids
from agentdatum.semantic.model import (
    Manifest,
    catalog_from_connection,
    validate_manifest,
    validate_policies,
)

Mode = Literal["subset", "nightly"]
Stage = Literal["validation", "review", "regression"]


@dataclass(frozen=True)
class Signoff:
    """A human decision about a caliber, kept outside CI's judgement.

    `covers` names the changed constructs, not the PR as a whole: one
    approval cannot cover a second breaking edit added after review.
    """

    pr: str
    reviewer: str
    decision: Literal["approved", "rejected"]
    reason: str
    covers: tuple[str, ...]

    @classmethod
    def from_dict(cls, record: Mapping[str, Any]) -> Signoff:
        return cls(
            pr=str(record["pr"]),
            reviewer=str(record["reviewer"]),
            decision=record["decision"],
            reason=str(record["reason"]),
            covers=tuple(str(item) for item in record.get("covers", ())),
        )

    @property
    def approved(self) -> bool:
        return bool(
            self.decision == "approved"
            and self.pr
            and self.reviewer
            and self.reason.strip()
        )


@dataclass(frozen=True)
class CIReport:
    stage: Stage
    ok: bool
    mode: Mode
    reason: str
    changes: tuple[Change, ...]
    affected: AffectedSet
    violations: tuple[str, ...]
    selected: tuple[str, ...]
    regression: LayeredReport | None
    signoff: Signoff | None

    @property
    def nightly(self) -> bool:
        return self.mode == "nightly"

    def render(self) -> str:
        counts = {
            kind: sum(change.kind == kind for change in self.changes)
            for kind in ("additive", "modification", "breaking")
        }
        breaking = {
            change.token for change in self.changes if change.kind == "breaking"
        }
        signed = (
            len(breaking & set(self.signoff.covers))
            if self.signoff and self.signoff.approved
            else 0
        )
        lines = [
            f"[ci] mode={self.mode} stage={self.stage} "
            f"ok={str(self.ok).lower()} reason={self.reason}",
            f"  validation: {len(self.violations)} violation(s)",
            f"  diff: {len(self.changes)} change(s) "
            f"additive={counts['additive']} "
            f"modification={counts['modification']} "
            f"breaking={counts['breaking']}",
            f"  paths: {', '.join(self.affected.files) or '-'}",
            f"  review: signed={signed}/{len(breaking)}, "
            f"uncovered={len(self.affected.uncovered)}",
            f"  selected: {len(self.selected)} item(s) "
            f"{', '.join(self.selected) or '-'}",
        ]
        if self.regression is None:
            lines.append("  regression: not run")
        else:
            lines.append(
                f"  regression: items={len(self.regression.results)} "
                f"passed={sum(item.passed for item in self.regression.results)} "
                f"failed={len(self.regression.failures)}"
            )
            lines.extend(
                f"    {result.render().strip()}" for result in self.regression.failures
            )
        lines.append(f"  nightly: {'yes' if self.nightly else 'no'}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "ok": self.ok,
            "mode": self.mode,
            "reason": self.reason,
            "changes": len(self.changes),
            "breaking": sum(change.kind == "breaking" for change in self.changes),
            "signed": sum(
                change.kind == "breaking"
                and self.signoff is not None
                and self.signoff.approved
                and change.token in self.signoff.covers
                for change in self.changes
            ),
            "paths": list(self.affected.files),
            "qids": list(self.affected.qids),
            "uncovered": len(self.affected.uncovered),
            "selected": list(self.selected),
            "violations": list(self.violations),
            "face_violations": sum(
                item.startswith("tool face:") for item in self.violations
            ),
            "nightly": self.nightly,
            "regression": self.regression.to_dict() if self.regression else None,
        }


def _violations(
    new: Manifest,
    conn: Any,
    index: RegressionIndex,
    cases: Sequence[Case],
    face: ToolFaceReport | None = None,
) -> tuple[str, ...]:
    lines = [
        f"{item.path}: {item.problem} | 修法：{item.fix}"
        for item in validate_manifest(
            new,
            catalog=catalog_from_connection(conn),
            query_ids=verified_query_ids(),
        )
    ]
    lines.extend(f"policy: {problem}" for problem in validate_policies(new))
    try:
        index.validate(new, cases)
    except ValueError as exc:
        lines.append(f"index: {exc}")
    if face is not None:
        lines.extend(f"tool face: {item}" for item in face.violations)
    return tuple(lines)


def semantic_ci(
    new: Manifest,
    *,
    old: Manifest,
    conn: Any,
    cases: Sequence[Case],
    index: RegressionIndex,
    mode: Mode = "subset",
    signoff: Signoff | None = None,
    require_signoff: bool = True,
    face: ToolFaceReport | None = None,
    old_sources: Mapping[str, str] | None = None,
    new_sources: Mapping[str, str] | None = None,
) -> CIReport:
    """Run the four gates in order and return one structured report.

    Nothing here raises on a red gate: a red report is a normal outcome
    that a hook, a workflow or the demo can print and act on. Only a
    programming error (an unknown mode, a malformed case) raises.
    """
    if mode not in ("subset", "nightly"):
        raise ValueError(f"unknown CI mode: {mode!r}")

    changes = diff_manifest(old, new, old_sources=old_sources, new_sources=new_sources)
    affected = impact_analysis(changes, new, index)
    selected = tuple(
        case.qid for case in cases if mode == "nightly" or case.qid in affected.qids
    )
    empty = CIReport(
        "validation",
        False,
        mode,
        "",
        changes,
        affected,
        (),
        selected,
        None,
        signoff,
    )

    violations = _violations(new, conn, index, cases, face)
    if violations:
        return _with(
            empty, stage="validation", reason="validation_failed", violations=violations
        )

    breaking = {change.token for change in changes if change.kind == "breaking"}
    if breaking and require_signoff:
        covered = set(signoff.covers) if signoff and signoff.approved else set()
        if not breaking <= covered:
            return _with(
                empty,
                stage="review",
                reason="business_signoff_required",
                violations=violations,
            )

    pool = DualLanePool(conn, new)
    active = tuple(case for case in cases if case.qid in selected)
    report = run_suite(active, conn, new, pool)
    ok = report.ok
    return _with(
        empty,
        stage="regression",
        reason="green" if ok else "regression_failed",
        violations=violations,
        regression=report,
    )


def _with(report: CIReport, **kwargs: Any) -> CIReport:
    from dataclasses import replace

    return replace(report, ok=kwargs.get("reason") == "green", **kwargs)


__all__ = [
    "CIReport",
    "Mode",
    "Signoff",
    "Stage",
    "semantic_ci",
]
