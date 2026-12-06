"""The same ambiguity cases under two interaction shapes.

Shape A (`guess`) has no entrance gate: a term with several readings is
resolved to the first option in the contract and no question is asked.
Shape B (`clarify`) runs the ch23 detector, resolves the user's answer
to exactly one option, and records it. Both shapes then compile the same
kind of intent and execute it on the same DuckDB connection.

Correctness is not decided by comparing the two arms with each other.
A case states the reading the user intended; for the cases with an
independently written golden SQL, DuckDB result-set equivalence is the
only judge of whether the selected reading was executed. Time-window
cases have no golden statement here: the window's descent into a filter
belongs to the query-side contract, and inventing one for an experiment
would be a stronger claim than the mechanism makes.

The answers fixture is a separate, constructed set: it measures whether
the answer boundary catches arithmetic, bare numbers, unknown slots and
declared assumptions. No model endpoint is called anywhere in this
module. The numbers it prints are mechanism counts and execution truth,
not behavioural evidence from a real model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import duckdb

from agentdatum.clarify import AmbiguityDetector, Clarifier
from agentdatum.grounding import ResultSheet, verify_claims
from agentdatum.judge import equivalent
from agentdatum.semantic.compile import CompileError, compile_intent
from agentdatum.semantic.model import Manifest, assemble_manifest
from agentdatum.semantic.policy import Subject, apply_policy
from agentdatum.semantic.sqlgen import generate
from agentdatum.semantic.truth import rows_of

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "fixtures" / "semantic" / "ch23_cases.jsonl"
ANSWERS = ROOT / "fixtures" / "semantic" / "ch23_answers.jsonl"
MANIFEST = ROOT / "fixtures" / "semantic" / "ch23.manifest.yaml"

Shape = Literal["guess", "clarify"]
Group = Literal["ambiguous", "settled", "fallback"]

# An arm that picks a metric must still be able to execute it. These two
# intents are the contract's own legal shapes, so a wrong guess is judged
# on a result set rather than on a compile refusal that could be blamed
# on the experiment's scaffolding.
GUESS_INTENTS: dict[str, dict[str, object]] = {
    "销售额": {"metrics": ["销售额"], "dimensions": ["products.cat"]},
    "订单数": {"metrics": ["订单数"], "dimensions": ["customers.city"]},
}


@dataclass(frozen=True)
class Case:
    qid: str
    group: Group
    question: str
    term: str
    kind: str | None
    intended: str
    user_answer: str | None
    resolved: str | None
    intent: dict[str, object] | None
    golden_sql: str | None
    note: str

    @classmethod
    def from_dict(cls, record: dict) -> Case:
        return cls(
            str(record["qid"]),
            cast(Group, str(record["group"])),
            str(record["question"]),
            str(record["term"]),
            record.get("kind"),
            str(record["intended"]),
            record.get("user_answer"),
            record.get("resolved"),
            dict(record["intent"]) if record.get("intent") else None,
            record.get("golden_sql"),
            str(record["note"]),
        )


@dataclass(frozen=True)
class AnswerCase:
    qid: str
    group: str
    rows: tuple[tuple[object, ...], ...]
    columns: tuple[str, ...]
    answer: str
    allowed: tuple[str, ...]
    expect_ok: bool
    expect_reasons: tuple[str, ...]
    note: str

    @classmethod
    def from_dict(cls, record: dict) -> AnswerCase:
        return cls(
            str(record["qid"]),
            str(record["group"]),
            tuple(tuple(row) for row in record["rows"]),
            tuple(str(c) for c in record["columns"]),
            str(record["answer"]),
            tuple(str(a) for a in record.get("allowed") or []),
            bool(record["expect_ok"]),
            tuple(str(r) for r in record.get("expect_reasons") or []),
            str(record["note"]),
        )


@dataclass(frozen=True)
class CaseResult:
    qid: str
    group: Group
    shape: Shape
    asked: bool
    reading: str
    intended: str
    correct: bool
    truth: str
    truth_ok: bool
    assumed: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "qid": self.qid,
            "group": self.group,
            "shape": self.shape,
            "asked": self.asked,
            "reading": self.reading,
            "intended": self.intended,
            "correct": self.correct,
            "truth": self.truth,
            "truth_ok": self.truth_ok,
            "assumed": self.assumed,
        }


@dataclass(frozen=True)
class AnswerResult:
    qid: str
    group: str
    ok: bool
    reasons: tuple[str, ...]
    expect_ok: bool
    matches_fixture: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "qid": self.qid,
            "group": self.group,
            "ok": self.ok,
            "expect_ok": self.expect_ok,
            "reasons": list(self.reasons),
            "matches_fixture": self.matches_fixture,
        }


def read_cases(path: Path = CASES) -> tuple[Case, ...]:
    return tuple(
        Case.from_dict(json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )


def read_answers(path: Path = ANSWERS) -> tuple[AnswerCase, ...]:
    return tuple(
        AnswerCase.from_dict(json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )


def _first_reading(manifest: Manifest, case: Case) -> str:
    """What an arm without a detector does: take the first legal reading.
    A settled caliber has already fixed its reading, so both arms agree
    there — the restraint the chapter promises."""
    detection = AmbiguityDetector(manifest).detect(case.question)
    if detection.request is not None:
        return detection.request.options[0].value
    for caliber in manifest.calibers:
        if any(phrase in case.question for phrase in caliber.phrases()):
            return caliber.default or ""
    return ""


def _truth(
    conn: duckdb.DuckDBPyConnection,
    manifest: Manifest,
    intent: dict[str, object] | None,
    golden_sql: str | None,
) -> tuple[str, bool]:
    """Fixture-side harness on the demo contract: compare_shapes assembles
    the fixture contract (assemble_manifest) and compares rows on the same
    DuckDB connection. Not a customer-engine door; stays fixture-typed."""
    if intent is None or golden_sql is None:
        return "not_applicable", True
    try:
        outcome = apply_policy(
            compile_intent(manifest, intent), Subject("admin"), manifest
        )
        assert outcome.plan is not None
        statement = generate(outcome.plan, manifest).canonical
        verdict = equivalent(
            list(rows_of(conn, statement)), list(rows_of(conn, golden_sql))
        )
        return verdict.reason, verdict.ok
    except (CompileError, AssertionError) as exc:
        return f"refused:{type(exc).__name__}", False


def check_answers(cases: tuple[AnswerCase, ...] = ()) -> tuple[AnswerResult, ...]:
    """The constructed answer cases. A case passes when the verifier's
    verdict AND its reasons match the fixture — catching a number for the
    wrong reason would still be a wrong mechanism."""
    results: list[AnswerResult] = []
    for case in cases or read_answers():
        sheet = ResultSheet.from_rows("SELECT", case.rows, case.columns)
        verdict = verify_claims(
            case.answer, sheet.claims, allowed_literals=case.allowed
        )
        reasons = tuple(item.reason for item in verdict.unsourced)
        results.append(
            AnswerResult(
                case.qid,
                case.group,
                verdict.ok,
                reasons,
                case.expect_ok,
                verdict.ok == case.expect_ok and reasons == case.expect_reasons,
            )
        )
    return tuple(results)


@dataclass(frozen=True)
class Comparison:
    cases: tuple[CaseResult, ...]
    answers: tuple[AnswerResult, ...]

    def summary(self) -> dict[str, object]:
        ambiguous = [c for c in self.cases if c.group == "ambiguous"]
        by_shape = {
            shape: [c for c in ambiguous if c.shape == shape]
            for shape in ("guess", "clarify")
        }
        truth_cases = [c for c in self.cases if c.truth != "not_applicable"]
        failures = [c for c in self.answers if not c.expect_ok]
        fallback = [
            c for c in self.cases if c.group == "fallback" and c.shape == "clarify"
        ]
        return {
            "cases": len(self.cases) // 2,
            "ambiguous": len(ambiguous) // 2,
            "settled": len([c for c in self.cases if c.group == "settled"]) // 2,
            "fallback": len(fallback),
            "guess_asked": sum(c.asked for c in by_shape["guess"]),
            "guess_correct": sum(c.correct for c in by_shape["guess"]),
            "clarify_asked": sum(c.asked for c in by_shape["clarify"]),
            "clarify_correct": sum(c.correct for c in by_shape["clarify"]),
            "fallback_assumed": sum(c.assumed for c in fallback),
            "truth_cases": len(truth_cases),
            "truth_pass": sum(c.truth_ok for c in truth_cases),
            "answers": len(self.answers),
            "answer_failures": len(failures),
            "answer_caught": sum(not a.ok for a in failures),
            "answer_fixture_pass": sum(a.matches_fixture for a in self.answers),
        }


def compare_shapes(
    conn: duckdb.DuckDBPyConnection,
    *,
    manifest: Manifest | None = None,
    cases_path: Path = CASES,
    answers_path: Path = ANSWERS,
) -> Comparison:
    contract = manifest or assemble_manifest(MANIFEST, conn)
    detector = Clarifier(contract)
    cases = read_cases(cases_path)
    answers = read_answers(answers_path)
    results: list[CaseResult] = []
    for case in cases:
        detection = detector.detect(case.question)
        for shape in ("guess", "clarify"):
            if shape == "guess":
                reading = _first_reading(contract, case)
                asked = False
                assumed = False
                intent = GUESS_INTENTS.get(reading)
            else:
                asked = detection.asked
                assumed = False
                reading = ""
                intent = case.intent
                if detection.request is not None:
                    assert case.user_answer is not None
                    resolution = detector.resolve(detection.request, case.user_answer)
                    reading = resolution.value
                    assumed = resolution.assumed
                else:
                    reading = case.intended
                    assumed = True
            if case.golden_sql is not None and intent is None:
                intent = case.intent
            truth, truth_ok = _truth(conn, contract, intent, case.golden_sql)
            correct = reading == case.intended and truth_ok
            results.append(
                CaseResult(
                    case.qid,
                    case.group,
                    cast(Shape, shape),
                    asked,
                    reading,
                    case.intended,
                    correct,
                    truth,
                    truth_ok,
                    assumed,
                )
            )
    return Comparison(tuple(results), check_answers(answers))
