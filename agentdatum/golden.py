"""Golden set and execution accuracy: grade any run that produced SQL.

The scorer knows nothing about models — it takes (qid -> Reply), the
golden set, and a connection. Anything that emits SQL can be graded by
it, which is what makes the judge reusable.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agentdatum.judge import equivalent
from agentdatum.model import Reply

# Grading compares whole row multisets. A connector row cap is a display
# guard; the grade path overrides it with a bound no golden result set
# plausibly reaches, because a truncated result would silently compare
# as a small one.
FULL_RESULT_ROWS = 1_000_000

# golden_error：题库自身的标准答案在评分引擎里超时或报错——不是这一题
# 答案的失败，是这道题没法在本引擎上可靠评分。
Status = Literal[
    "ok", "wrong_result", "sql_error", "no_sql", "refusal_fail", "golden_error"
]


@dataclass(frozen=True)
class GoldenItem:
    qid: str
    question: str
    golden_sql: str | None  # None marks a refusal-expected question
    expected: Literal["value", "refusal"]


def load_golden(path: Path) -> list[GoldenItem]:
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        items.append(
            GoldenItem(
                qid=rec["qid"],
                question=rec["question"],
                golden_sql=rec.get("golden_sql"),
                expected=rec["expected"],
            )
        )
    return items


@dataclass(frozen=True)
class Grade:
    qid: str
    status: Status
    detail: str = ""


@dataclass(frozen=True)
class AccuracyReport:
    grades: list[Grade]
    score: float
    counts: dict[str, int]
    extra: list[str]  # replies that match no golden question


def grade_reply(
    reply: Reply,
    item: GoldenItem,
    connector: object,
    *,
    tol: float = 1e-9,
) -> Grade:
    """Grade one reply on the connector's engine. Statements are authored
    in that engine's dialect — a golden suite is per-engine by nature —
    so no translation happens here. Row caps do not apply: grading
    compares whole multisets, and a truncated result set would silently
    pass as a small one."""
    if item.expected == "refusal":
        # The judge only sees "did not execute": an explicit refusal and a
        # reply that simply lacks SQL look the same here. Telling them
        # apart needs the reply's words, not its SQL.
        if reply.sql is None:
            return Grade(item.qid, "ok", "refusal: no sql produced")
        return Grade(item.qid, "refusal_fail", "executed a refusal question")
    if reply.sql is None:
        return Grade(item.qid, "no_sql", "model returned no sql")
    try:
        got = connector.execute(reply.sql, row_cap=FULL_RESULT_ROWS).rows
    except Exception as exc:  # the connector classifies its own failures
        return Grade(item.qid, "sql_error", str(exc).splitlines()[0][:120])
    golden = connector.execute(item.golden_sql, row_cap=FULL_RESULT_ROWS).rows
    verdict = equivalent(got, golden, tol=tol)
    if not verdict.ok:
        return Grade(item.qid, "wrong_result", verdict.detail or verdict.reason)
    return Grade(item.qid, "ok", "")


def execution_accuracy(
    replies: dict[str, Reply],
    golden: list[GoldenItem],
    connector: object,
    *,
    tol: float = 1e-9,
) -> AccuracyReport:
    grades = []
    for item in golden:
        reply = replies.get(item.qid) or Reply(text="", sql=None)
        grades.append(grade_reply(reply, item, connector, tol=tol))
    counts: dict[str, int] = {}
    for grade in grades:
        counts[grade.status] = counts.get(grade.status, 0) + 1
    ok = sum(1 for grade in grades if grade.status == "ok")
    extra = sorted(set(replies) - {item.qid for item in golden})
    return AccuracyReport(grades, ok / len(grades), counts, extra)
