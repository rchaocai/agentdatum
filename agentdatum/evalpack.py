"""Evaluate a configuration, not a model.

A single run answers one question. A product answers a distribution of
questions, repeatedly, at a cost, within a latency budget. This module
measures the second thing. The unit of evaluation is an EvalConfig: the
four switches the preceding chapters built — how context is supplied,
whether a planner is attached, whether the fan-out tool is on the face,
and what the budget ceilings are. The model behind every configuration
in the mechanism track is the same scripted adapter; what differs is
the machinery around it.

Three facts are kept separate on purpose:

* The grade comes from executing the final SQL against DuckDB and
  comparing result sets (ch03). Nothing about the trajectory is
  rewarded — a beautiful exploration with a wrong result is wrong.
* Cost and latency are derived from the append-only event log (ch15).
  No second meter exists to drift away from the log.
* pass^k is computed over a task-by-repeat matrix of those grades.
  A high single-run score says nothing about reliability.

The judge is evaluated too. LLMJudge scores an answer with a model;
compare_judgments puts those scores beside the execution truth. A
judge is a cheap filter, never the final arbiter.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import statistics
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from agentdatum.agent import Agent
from agentdatum.budget import Budget
from agentdatum.context import BM25Retriever, ContextBuilder
from agentdatum.golden import GoldenItem, Status, grade_reply, load_golden
from agentdatum.messages import Message, ToolSpec
from agentdatum.model import (
    AgentModel,
    Reply,
    ScriptedModel,
    extract_sql,
)
from agentdatum.planning import Plan, ScriptedPlanner, Step
from agentdatum.semantic.model import Manifest
from agentdatum.semantic.policy import Subject, SubjectContext
from agentdatum.session import Event, SessionStore, step_clock
from agentdatum.subagents import SubagentSpawner, make_dispatch_tool
from agentdatum.tools import default_registry
from agentdatum.trace import derive_spans, read_log, render_terminal

# Curated, not dumped: real column names, real enum values, the NULL
# corner — structural facts only. This is the PHYSICAL face of the
# Southwind fixture, the evaluation pack's own database. It lives here,
# next to the pack it describes, not in the tool module: a serving
# deployment derives its physical face from its own contract instead
# (manifest_table_docs), so the two can never drift apart.
TABLE_DOCS: dict[str, str] = {
    "customers": """customers(
  cust_id INTEGER 主键, name VARCHAR,
  city VARCHAR 可为 NULL（约 3%）,
  level VARCHAR 取值 bronze/silver/gold,
  created_at TIMESTAMP
)""",
    "orders": """orders(
  order_id INTEGER 主键, cust_id INTEGER → customers.cust_id,
  amt INTEGER, sts VARCHAR, pay_channel VARCHAR, created_at TIMESTAMP
)
  sts 实际取值（大小写混杂）: paid, Paid, PAID, refunded, PENDING, Cancelled
  pay_channel 实际取值（大小写混杂）: alipay, wxpay, Alipay, WXPAY, card""",
    "refunds": """refunds(
  refund_id INTEGER 主键, order_id INTEGER → orders.order_id,
  amt DECIMAL, reason VARCHAR, created_at TIMESTAMP
)""",
    "products": (
        "products(prod_id INTEGER 主键, name VARCHAR, cat VARCHAR, price DECIMAL)"
    ),
    "order_items": """order_items(
  item_id INTEGER 主键, order_id INTEGER → orders.order_id,
  prod_id INTEGER → products.prod_id, qty INTEGER, unit_price DECIMAL
)""",
    "events": (
        "events(cust_id INTEGER → customers.cust_id, event_type VARCHAR, ts TIMESTAMP)"
    ),
}

ContextPolicy = Literal["full", "selective"]
TaskKind = Literal["single", "multi"]
JudgeMode = Literal["answer", "trace"]
Bias = Literal["lenient", "strict", "balanced"]

TASK_KINDS: tuple[TaskKind, ...] = ("single", "multi")
CONTEXT_POLICIES: tuple[ContextPolicy, ...] = ("full", "selective")

# The default ceilings are wide enough for a three-turn scripted run and
# for an assembled context brief. A budget is part of the configuration:
# comparing an 8-turn agent with a 2-turn agent and calling the difference
# a mechanism effect would be a measurement error.
DEFAULT_BUDGET = Budget(
    max_turns=8, max_tokens=80_000, max_tool_calls=16, wall_clock_s=60.0
)

# Scripted runs share one epoch so their logs are byte-identical. A live
# run passes clock_t0=None and lets the session stamp real wall time —
# otherwise its latency column would measure counted ticks, not seconds.
DEFAULT_CLOCK_T0 = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)

JUDGE_SYSTEM = (
    "你是数据问答答案的评审。只依据题面与答案文本判断是否答对，"
    "不执行 SQL，也不要补写答案。\n"
    '只输出一个 JSON 对象，形如 {"score": 1, "reason": "不超过 40 字的理由"}。\n'
    "score 为 1 表示你认为答案正确，为 0 表示错误、答非所问或未作答。\n"
    "不要输出 JSON 之外的文字，不要使用代码围栏。"
)

JUDGE_PROMPT = """题面：
{question}

待评答案：
{answer}
{trace}
请给出 score 与 reason。"""

TRACE_SECTION = """
本次运行的轨迹摘要（仅供判断过程是否完整，不代表结果正确）：
{trace}
"""


class PoolOverlapError(ValueError):
    """Two question pools share a qid or a question. Evaluation that
    reuses development questions measures memorisation, not a system."""


class EvalDataError(ValueError):
    """A malformed task, trial matrix, or judgment set. Aggregating
    dirty data silently would put a wrong number in a table nobody
    can trace back to a run."""


def _display_width(text: str) -> int:
    # Same east-Asian width rule ch02 used for its attribution table:
    # CJK glyphs occupy two terminal cells, so str.ljust misaligns them.
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def render_table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    """A plain terminal table. Widths come from rendered cells, not from
    len(): a Chinese column head is twice as wide as its character count."""
    cells = [[str(c) for c in row] for row in rows]
    heads = [str(h) for h in headers]
    for i, row in enumerate(cells, 1):
        if len(row) != len(heads):
            raise EvalDataError(
                f"table row {i} has {len(row)} cells, expected {len(heads)}"
            )
    widths = [
        max([_display_width(h)] + [_display_width(r[i]) for r in cells])
        for i, h in enumerate(heads)
    ]
    line = "  ".join(_pad(h, w) for h, w in zip(heads, widths, strict=True))
    rule = "  ".join("-" * w for w in widths)
    body = [
        "  ".join(_pad(c, w) for c, w in zip(row, widths, strict=True)) for row in cells
    ]
    return "\n".join([line, rule, *body])


@dataclass(frozen=True)
class EvalTask:
    """One question in the evaluation pool. golden_sql is the only
    truth: the note, the kind, and the question text never decide a grade."""

    qid: str
    question: str
    golden_sql: str | None
    expected: Literal["value", "refusal"]
    kind: TaskKind
    pool: str = "eval"

    def golden_item(self) -> GoldenItem:
        return GoldenItem(
            qid=self.qid,
            question=self.question,
            golden_sql=self.golden_sql,
            expected=self.expected,
        )


def load_eval_tasks(path: Path, *, pool: str = "eval") -> tuple[EvalTask, ...]:
    """Load and validate a question pool before anything is aggregated.

    Duplicate ids, an unknown kind, a value question without SQL, or a
    refusal question with SQL are all rejected here — a run that later
    produces a confusing grade is harder to diagnose than this line.
    """
    tasks: list[EvalTask] = []
    seen: set[str] = set()
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        rec = json.loads(line)
        qid = str(rec.get("qid", ""))
        kind = rec.get("kind")
        expected = rec.get("expected")
        golden_sql = rec.get("golden_sql")
        question = str(rec.get("question", ""))
        if not qid or not question:
            raise EvalDataError(f"{path.name}:{lineno}: empty qid or question")
        if qid in seen:
            raise EvalDataError(f"{path.name}:{lineno}: duplicate qid {qid!r}")
        if kind not in TASK_KINDS:
            raise EvalDataError(f"{path.name}:{lineno}: unknown kind {kind!r}")
        if expected not in ("value", "refusal"):
            raise EvalDataError(f"{path.name}:{lineno}: unknown expected {expected!r}")
        if (expected == "value") != (golden_sql is not None):
            raise EvalDataError(
                f"{path.name}:{lineno}: golden_sql must exist iff expected=value"
            )
        seen.add(qid)
        tasks.append(EvalTask(qid, question, golden_sql, expected, kind, pool=pool))
    if not tasks:
        raise EvalDataError(f"{path.name}: empty pool")
    return tuple(tasks)


def _normalize_question(text: str) -> str:
    return "".join(text.split())


@dataclass(frozen=True)
class PoolIsolation:
    left: str
    right: str
    left_size: int
    right_size: int
    shared_qids: tuple[str, ...]
    shared_questions: tuple[str, ...]

    @property
    def clean(self) -> bool:
        return not self.shared_qids and not self.shared_questions

    def render(self) -> str:
        return (
            f"pool {self.left} n={self.left_size} / pool {self.right} "
            f"n={self.right_size}  shared_qids={len(self.shared_qids)} "
            f"shared_questions={len(self.shared_questions)}  "
            f"isolation={'ok' if self.clean else 'FAILED'}"
        )


def assert_disjoint_pools(
    tasks: Sequence[EvalTask],
    reference: Sequence[GoldenItem],
    *,
    left: str = "eval",
    right: str = "development",
) -> PoolIsolation:
    """Physical isolation: different files, different ids, different
    wording. Rewriting a question's wording without moving its SQL is
    allowed — the same golden query can be asked two ways, but the pool
    must not contain the exact development question."""
    task_ids = {t.qid for t in tasks}
    ref_ids = {g.qid for g in reference}
    task_text = {_normalize_question(t.question) for t in tasks}
    ref_text = {_normalize_question(g.question) for g in reference}
    shared_qids = tuple(sorted(task_ids & ref_ids))
    shared_text = tuple(sorted(task_text & ref_text))
    report = PoolIsolation(
        left, right, len(tasks), len(reference), shared_qids, shared_text
    )
    if not report.clean:
        raise PoolOverlapError(
            f"pools overlap: qids={shared_qids} questions={shared_text}"
        )
    return report


def load_reference_pool(path: Path) -> tuple[GoldenItem, ...]:
    return tuple(load_golden(path))


# ---------------------------------------------------------------------------
# pass^k
# ---------------------------------------------------------------------------


def _all_successful_subsets(c: int, n: int, k: int) -> float:
    """C(c,k)/C(n,k): of n trials with c successes, the fraction of
    k-subsets that are all successful. This is the unbiased estimator
    τ-bench uses; with k=n it degenerates to 'all n trials passed'."""
    if k < 0 or k > n or c < 0 or c > n:
        raise ValueError(f"invalid c={c}, n={n}, k={k}")
    return math.comb(c, k) / math.comb(n, k)


def pass_at_k(scores: Sequence[Sequence[bool]], k: int) -> float:
    """pass^k over a task-by-repeat matrix.

    scores[t][r] is whether task t passed repeat r. Every task must have
    the same n; k must be within 1..n. A task with c successes
    contributes C(c,k)/C(n,k), and the result is the mean over tasks.
    """
    if not scores:
        raise EvalDataError("pass_at_k needs at least one task")
    widths = {len(row) for row in scores}
    if len(widths) != 1:
        raise EvalDataError(f"uneven repeat counts: {sorted(widths)}")
    n = widths.pop()
    if n == 0:
        raise EvalDataError("pass_at_k needs at least one repeat")
    if not 1 <= k <= n:
        raise EvalDataError(f"k={k} outside 1..{n}")
    return statistics.fmean(
        _all_successful_subsets(sum(1 for ok in row if ok), n, k) for row in scores
    )


def pass_curve(scores: Sequence[Sequence[bool]]) -> tuple[float, ...]:
    """pass^1 ... pass^n. Non-increasing by construction: requiring one
    more successful trial cannot make more tasks qualify."""
    n = len(scores[0]) if scores else 0
    return tuple(pass_at_k(scores, k) for k in range(1, n + 1))


# ---------------------------------------------------------------------------
# Derived cost and latency
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunMetrics:
    """One trial's bill. All four values come from the event log."""

    tokens: int
    turns: int
    tool_calls: int
    wall_ms: float


def metrics_from_events(events: Sequence[Event], *, session_id: str = "") -> RunMetrics:
    """Fold the log with ch15's derivation rather than counting again.

    A second meter would disagree with the log the day a retry, a
    compaction, or a plan step writes one more event. The span tree
    already holds per-turn token counts and paired tool calls.
    """
    tree = derive_spans(events, session_id=session_id)
    steps = tree.by_kind("step")
    tokens = sum(
        int(s.attributes.get("gen_ai.usage.input_tokens", 0))
        + int(s.attributes.get("gen_ai.usage.output_tokens", 0))
        for s in steps
    )
    return RunMetrics(
        tokens=tokens,
        turns=len(steps),
        tool_calls=len(tree.by_kind("tool")),
        wall_ms=tree.root().duration_ms,
    )


def metrics_from_log(path: Path) -> RunMetrics:
    from agentdatum.trace import read_log

    return metrics_from_events(read_log(path), session_id=path.stem)


def _quantile(values: Sequence[float], q: float) -> float:
    """Linear interpolation between order statistics. With n=5 a p90 is
    a description of five numbers, not a confidence bound — the book
    states that wherever such a number is printed."""
    ordered = sorted(values)
    if not ordered:
        raise EvalDataError("no samples")
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


@dataclass(frozen=True)
class MetricSummary:
    name: str
    n: int
    minimum: float
    p50: float
    p90: float
    maximum: float
    mean: float

    @classmethod
    def from_values(cls, name: str, values: Sequence[float]) -> MetricSummary:
        if not values:
            raise EvalDataError(f"no samples for {name}")
        data = [float(v) for v in values]
        return cls(
            name=name,
            n=len(data),
            minimum=min(data),
            p50=statistics.median(data),
            p90=_quantile(data, 0.9),
            maximum=max(data),
            mean=statistics.fmean(data),
        )


@dataclass(frozen=True)
class CostLatencyReport:
    """Three indicators, four measurements each. tokens and wall time
    are means plus spread; turns and tool calls explain where they came
    from. Rendering is a view — the report holds numbers only."""

    summaries: tuple[MetricSummary, ...]

    @classmethod
    def from_runs(cls, trials: Sequence[TrialResult]) -> CostLatencyReport:
        if not trials:
            raise EvalDataError("no trials to aggregate")
        values: dict[str, list[float]] = {
            "tokens": [t.metrics.tokens for t in trials],
            "turns": [t.metrics.turns for t in trials],
            "tool_calls": [t.metrics.tool_calls for t in trials],
            "wall_ms": [t.metrics.wall_ms for t in trials],
        }
        return cls(
            tuple(MetricSummary.from_values(name, v) for name, v in values.items())
        )

    def by_name(self, name: str) -> MetricSummary:
        return next(s for s in self.summaries if s.name == name)

    def render(self) -> str:
        rows = [
            (
                s.name,
                s.n,
                f"{s.mean:.1f}",
                f"{s.p50:.1f}",
                f"{s.p90:.1f}",
                f"{s.minimum:.0f}..{s.maximum:.0f}",
            )
            for s in self.summaries
        ]
        return render_table(("metric", "n", "mean", "p50", "p90", "min..max"), rows)


# ---------------------------------------------------------------------------
# Configuration, trials, reports
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvalConfig:
    """The unit of evaluation. Frozen: a switch flipped halfway through
    a run makes the report describe two systems at once."""

    name: str
    context_policy: ContextPolicy = "full"
    planning_on: bool = False
    subagents_on: bool = False
    budget: Budget = field(default_factory=lambda: DEFAULT_BUDGET)

    def switches(self) -> dict[str, object]:
        """One flat map of everything that can differ between two runs.
        Keeping the switches as data is what lets a matrix be printed,
        hashed, and re-run without reading four constructor calls."""
        return {
            "context_policy": self.context_policy,
            "planning_on": self.planning_on,
            "subagents_on": self.subagents_on,
            "max_turns": self.budget.max_turns,
            "max_tokens": self.budget.max_tokens,
            "max_tool_calls": self.budget.max_tool_calls,
            "wall_clock_s": self.budget.wall_clock_s,
        }

    def label(self) -> str:
        c = "S" if self.context_policy == "selective" else "F"
        return f"C={c} P={int(self.planning_on)} A={int(self.subagents_on)}"


@dataclass(frozen=True)
class TrialResult:
    config: str
    qid: str
    kind: TaskKind
    repeat: int
    status: Status
    stopped: str
    metrics: RunMetrics
    session_id: str

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, object]:
        return {
            "config": self.config,
            "qid": self.qid,
            "kind": self.kind,
            "repeat": self.repeat,
            "status": self.status,
            "stopped": self.stopped,
            "tokens": self.metrics.tokens,
            "turns": self.metrics.turns,
            "tool_calls": self.metrics.tool_calls,
            "wall_ms": round(self.metrics.wall_ms, 1),
            "session_id": self.session_id,
        }


@dataclass(frozen=True)
class EvalReport:
    """Everything a configuration produced. scores() and pass_curve()
    are views over the same trials; no second copy of the outcomes is
    stored for them to disagree with."""

    config: EvalConfig
    tasks: tuple[EvalTask, ...]
    repeats: int
    trials: tuple[TrialResult, ...]

    def scores(self) -> tuple[tuple[bool, ...], ...]:
        by_key = {(t.qid, t.repeat): t.ok for t in self.trials}
        try:
            return tuple(
                tuple(by_key[(task.qid, r)] for r in range(self.repeats))
                for task in self.tasks
            )
        except KeyError as exc:
            raise EvalDataError(f"missing trial: {exc}") from exc

    def success_rate(self) -> float:
        rows = self.scores()
        return sum(sum(1 for ok in row if ok) for row in rows) / (
            len(rows) * self.repeats
        )

    def pass_curve(self) -> tuple[float, ...]:
        return pass_curve(self.scores())

    def cost_latency(self) -> CostLatencyReport:
        return CostLatencyReport.from_runs(self.trials)

    def by_kind(self, kind: TaskKind) -> EvalReport:
        tasks = tuple(t for t in self.tasks if t.kind == kind)
        trials = tuple(t for t in self.trials if t.kind == kind)
        return EvalReport(self.config, tasks, self.repeats, trials)

    def render_curve(self) -> str:
        curve = self.pass_curve()
        rows = [(f"pass^{k}", f"{v:.3f}") for k, v in enumerate(curve, 1)]
        return render_table(("k", self.config.name), rows)


@dataclass(frozen=True)
class ScoreRow:
    config: str
    switches: str
    kind: str
    tasks: int
    trials: int
    success: float
    pass_last: float
    tokens: float
    wall_p50: float


def scorecard_rows(reports: Sequence[EvalReport]) -> tuple[ScoreRow, ...]:
    """One row per configuration and task type, plus an 'all' row. The
    matrix is the part-closing table: columns are the three indicators,
    rows are the switches that were actually changed."""
    rows: list[ScoreRow] = []
    for report in reports:
        groups: list[tuple[str, EvalReport]] = [("all", report)]
        groups.extend((kind, report.by_kind(kind)) for kind in TASK_KINDS)
        for kind, part in groups:
            if not part.tasks or not part.trials:
                continue
            cost = part.cost_latency()
            rows.append(
                ScoreRow(
                    config=report.config.name,
                    switches=report.config.label(),
                    kind=kind,
                    tasks=len(part.tasks),
                    trials=len(part.trials),
                    success=part.success_rate(),
                    pass_last=part.pass_curve()[-1],
                    tokens=cost.by_name("tokens").mean,
                    wall_p50=cost.by_name("wall_ms").p50,
                )
            )
    return tuple(rows)


def render_scorecard(rows: Sequence[ScoreRow], *, baseline: str | None = None) -> str:
    """Delta columns compare against one named configuration. A small
    pool makes one question worth 100/n percent, so differences are
    printed as question counts too, not just percentages."""
    base = {r.kind: r for r in rows if r.config == baseline} if baseline else {}
    table: list[tuple[object, ...]] = []
    for r in rows:
        b = base.get(r.kind)
        delta = f"{r.success - b.success:+.3f}" if b else "-"
        token_delta = f"{r.tokens - b.tokens:+.0f}" if b else "-"
        table.append(
            (
                r.config,
                r.switches,
                r.kind,
                f"{r.tasks}/{r.trials}",
                f"{r.success:.3f}",
                f"{r.pass_last:.3f}",
                delta,
                f"{r.tokens:.0f}",
                token_delta,
                f"{r.wall_p50:.0f}",
            )
        )
    return render_table(
        (
            "config",
            "switches",
            "kind",
            "tasks/trials",
            "success",
            "pass^k",
            "Δsuccess",
            "tokens",
            "Δtokens",
            "p50 ms",
        ),
        table,
    )


# ---------------------------------------------------------------------------
# The harness
# ---------------------------------------------------------------------------


class HarnessEval:
    """Assemble a configuration, run the pool repeats times, grade by
    execution truth, aggregate three indicators.

    Nothing is sampled here. In the scripted track every trial replays
    one pre-recorded trajectory, keyed by (config, qid, repeat): even
    the unstable runs are facts on disk, so a pass^k curve can be
    reproduced byte for byte. A live adapter can be injected through
    model_factory; the harness then stops keying the transcript and
    leaves the variance to the model.
    """

    def __init__(
        self,
        tasks: Sequence[EvalTask],
        connector: object,
        *,
        repeats: int = 5,
        sessions_root: Path,
        transcript: Path | None = None,
        glossary: Path | None = None,
        manifest: Manifest | None = None,
        script_keys: Mapping[str, str] | None = None,
        model_factory: Callable[[], AgentModel] | None = None,
        records_path: Path | None = None,
        clock_t0: datetime | None = DEFAULT_CLOCK_T0,
        subject: Subject | None = None,
    ) -> None:
        if repeats < 1:
            raise EvalDataError("repeats must be >= 1")
        if model_factory is None and transcript is None:
            raise EvalDataError("scripted runs need a transcript")
        self._tasks = tuple(tasks)
        self._connector = connector
        self._repeats = repeats
        self._sessions_root = sessions_root
        self._transcript = transcript
        self._glossary = glossary
        # The manifest is passed already assembled (assemble_manifest
        # gates it against the live catalog); a broken contract refuses
        # assembly before any trial runs, not during one.
        self._manifest = manifest
        self._script_keys = dict(script_keys or {})
        self._model_factory = model_factory
        self._records_path = records_path
        self._clock_t0 = clock_t0
        self._scripted = model_factory is None
        # The harness compares mechanism switches over ch16's golden
        # pool; it binds one subject for the whole run so the compiled
        # lane has a trusted identity. Its scripted trajectories still
        # use the raw lane, deliberately re-enabled below: changing the
        # tool face would change what the switch comparison measures.
        self._subjects = SubjectContext()
        self._subjects.bind(subject or Subject("admin"))

    def _model(self) -> AgentModel:
        if self._scripted:
            # A fresh cursor per trial: reusing one ScriptedModel would
            # make repeat 2 consume repeat 1's remaining turns.
            return ScriptedModel(self._transcript)  # type: ignore[arg-type]
        return self._model_factory()  # type: ignore[misc]

    def _qid(self, config: EvalConfig, task: EvalTask, repeat: int) -> str:
        if not self._scripted:
            return task.qid
        key = self._script_keys.get(config.name, config.name)
        return f"{key}.{task.qid}.r{repeat}"

    def _assemble(
        self,
        config: EvalConfig,
        model: AgentModel,
        store: SessionStore,
        *,
        session_id: str,
    ) -> Agent:
        registry = default_registry(
            self._connector,
            manifest=self._manifest,
            subjects=self._subjects,
            allow_raw=True,
            table_docs=TABLE_DOCS,
        )
        builder = None
        if config.context_policy == "selective":
            if self._glossary is None:
                raise EvalDataError("selective context needs a glossary path")
            builder = ContextBuilder.from_project(
                self._glossary, catalog=TABLE_DOCS, retriever=BM25Retriever()
            )
        planner = None
        if config.planning_on:
            # A one-step plan is what ch12's live router produced for
            # single-SQL questions. Supplying it here keeps the planner
            # a real component rather than a boolean the loop ignores.
            planner = ScriptedPlanner(
                plans=[
                    Plan(
                        steps=(
                            Step(
                                id="s1",
                                goal="按题面口径给出最终 SQL",
                                acceptance="执行结果与 golden 等价",
                                tool_hint="run_sql",
                            ),
                        )
                    )
                ]
            )
        if config.subagents_on:
            spawner = SubagentSpawner(
                model, registry.subset(("get_schema", "run_sql")), store
            )
            spec, dispatch = make_dispatch_tool(
                spawner,
                sub_budget=Budget(max_turns=8, max_tokens=40_000),
                sid_prefix=f"{session_id}.sub.",
                qid_prefix=session_id,
            )
            registry.register(spec, cast(Callable[..., str], dispatch))
        return Agent(
            model,
            registry,
            store,
            budget=config.budget,
            builder=builder,
            planner=planner,
        )

    def run(self, config: EvalConfig) -> EvalReport:
        root = self._sessions_root / config.name
        # Session ids are derived from (config, qid, repeat), so a second
        # evaluation of the same configuration must start from an empty
        # directory — otherwise its logs would splice two runs together.
        if root.exists():
            shutil.rmtree(root)
        store = SessionStore(root)
        trials: list[TrialResult] = []
        records: list[str] = []
        for repeat in range(self._repeats):
            for task in self._tasks:
                session_id = f"{config.name}.{task.qid}.r{repeat}"
                model = self._model()
                agent = self._assemble(config, model, store, session_id=session_id)
                run = agent.answer(
                    task.question,
                    qid=self._qid(config, task, repeat),
                    session_id=session_id,
                    # The scripted pool is single-step. A planner attached
                    # as a switch must not reroute these questions into
                    # the plan lane; routing is a separate variable.
                    multi=False,
                    clock=(
                        step_clock(self._clock_t0)
                        if self._clock_t0 is not None
                        else None
                    ),
                )
                reply = Reply(text=run.final or "", sql=extract_sql(run.final or ""))
                grade = grade_reply(reply, task.golden_item(), self._connector)
                metrics = metrics_from_events(
                    store.load(session_id).events, session_id=session_id
                )
                trial = TrialResult(
                    config=config.name,
                    qid=task.qid,
                    kind=task.kind,
                    repeat=repeat,
                    status=grade.status,
                    stopped=run.stopped,
                    metrics=metrics,
                    session_id=session_id,
                )
                trials.append(trial)
                records.append(json.dumps(trial.to_dict(), ensure_ascii=False))
        if self._records_path is not None:
            self._records_path.parent.mkdir(parents=True, exist_ok=True)
            with self._records_path.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(records) + "\n")
        return EvalReport(config, self._tasks, self._repeats, tuple(trials))


# ---------------------------------------------------------------------------
# The judge and the judgment of the judge
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JudgeVerdict:
    qid: str
    score: int  # 0 or 1
    reason: str
    mode: JudgeMode
    model: str
    parsed: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "qid": self.qid,
            "score": self.score,
            "reason": self.reason,
            "mode": self.mode,
            "model": self.model,
            "parsed": self.parsed,
        }


def parse_verdict(text: str) -> tuple[int, str] | None:
    """Extract the first JSON object with a 0/1 score. A malformed
    review is not a negative review: the caller records parsed=False so
    a parsing failure cannot masquerade as a judgment."""
    match = re.search(r"\{[^{}]*\}", text, flags=re.DOTALL)
    if match is None:
        return None
    try:
        rec = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    raw = rec.get("score")
    if isinstance(raw, bool):
        score = int(raw)
    elif isinstance(raw, int) and raw in (0, 1):
        score = raw
    elif isinstance(raw, str) and raw.strip() in ("0", "1"):
        score = int(raw.strip())
    else:
        return None
    reason = str(rec.get("reason", ""))[:120]
    return score, reason


class LLMJudge:
    """Score one answer with a model. The prompt never contains the
    golden SQL — a judge that can read the answer key measures leakage,
    not judgment. trace_text is optional and is labeled as process, not
    proof: a tidy trajectory with a wrong result is still wrong."""

    def __init__(
        self,
        adapter: AgentModel,
        *,
        model_name: str = "scripted",
        with_trace: bool = False,
    ) -> None:
        self._adapter = adapter
        self._model_name = model_name
        self._with_trace = with_trace

    def judge(
        self,
        task: EvalTask,
        answer: str,
        *,
        trace_text: str | None = None,
    ) -> JudgeVerdict:
        mode: JudgeMode = "trace" if self._with_trace and trace_text else "answer"
        section = (
            TRACE_SECTION.format(trace=trace_text)
            if mode == "trace" and trace_text
            else ""
        )
        prompt = JUDGE_PROMPT.format(
            question=task.question, answer=answer or "(未作答)", trace=section
        )
        reply = self._adapter.ask_turn(
            [Message("system", text=JUDGE_SYSTEM), Message("user", text=prompt)],
            [],  # a judge has no tools to call
            qid=None,
        )
        parsed = parse_verdict(reply.text)
        if parsed is None:
            return JudgeVerdict(
                qid=task.qid,
                score=0,
                reason=f"unparsed: {reply.text.strip()[:80]}",
                mode=mode,
                model=self._model_name,
                parsed=False,
            )
        score, reason = parsed
        return JudgeVerdict(
            qid=task.qid,
            score=score,
            reason=reason,
            mode=mode,
            model=self._model_name,
            parsed=True,
        )


class ScriptedJudgeModel:
    """Serve pre-recorded reviews in order. Unlike ScriptedModel this
    adapter ignores qid: a review is keyed by its position in the batch,
    so the same answer can be judged by several scripted judges."""

    def __init__(self, replies: Sequence[str]) -> None:
        self._replies = tuple(replies)
        self._cursor = 0

    def ask_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        qid: str | None = None,
        max_tokens: int | None = None,
    ) -> Reply:
        if self._cursor >= len(self._replies):
            raise KeyError(f"scripted reviews exhausted at {self._cursor}")
        text = self._replies[self._cursor]
        self._cursor += 1
        return Reply(text=text)


@dataclass(frozen=True)
class Agreement:
    """The 2x2 comparison of a judge against execution truth. fp is the
    dangerous cell: an answer that is wrong in the database but passes
    review. fn is the conservative error: a correct answer rejected."""

    tp: int
    fp: int
    fn: int
    tn: int
    unparsed: int = 0

    @property
    def n(self) -> int:
        return self.tp + self.fp + self.fn + self.tn

    @property
    def rate(self) -> float:
        return (self.tp + self.tn) / self.n if self.n else 0.0

    @property
    def bias(self) -> Bias:
        if self.fp > self.fn:
            return "lenient"
        if self.fn > self.fp:
            return "strict"
        return "balanced"

    @property
    def false_pass_rate(self) -> float:
        return self.fp / (self.fp + self.tn) if self.fp + self.tn else 0.0

    def render(self) -> str:
        rows = [
            ("judge=1", self.tp, self.fp),
            ("judge=0", self.fn, self.tn),
        ]
        table = render_table(("", "truth=1", "truth=0"), rows)
        return (
            f"{table}\n"
            f"  agreement={self.rate:.3f}  bias={self.bias}  "
            f"fp={self.fp} fn={self.fn} false_pass_rate={self.false_pass_rate:.3f}"
            f"  unparsed={self.unparsed}"
        )


def compare_judgments(
    verdicts: Sequence[JudgeVerdict], truths: Mapping[str, bool]
) -> Agreement:
    """Align reviews with truth by qid. Duplicate or unknown qids are
    rejected rather than silently dropped: dropping one bad answer would
    inflate the agreement rate by exactly the amount that matters."""
    seen: set[str] = set()
    tp = fp = fn = tn = unparsed = 0
    for v in verdicts:
        if v.qid in seen:
            raise EvalDataError(f"duplicate judgment for {v.qid!r}")
        if v.qid not in truths:
            raise EvalDataError(f"no execution truth for {v.qid!r}")
        if not v.parsed:
            unparsed += 1
        truth = truths[v.qid]
        if v.score == 1 and truth:
            tp += 1
        elif v.score == 1:
            fp += 1
        elif truth:
            fn += 1
        else:
            tn += 1
        seen.add(v.qid)
    return Agreement(tp, fp, fn, tn, unparsed)


def truth_from_trials(
    trials: Sequence[TrialResult], *, repeat: int = 0
) -> dict[str, bool]:
    """Execution truth for one repeat, keyed by qid. This is the only
    input a judge may be compared against; a model's own confidence is
    not a truth source."""
    return {t.qid: t.ok for t in trials if t.repeat == repeat}


def answer_from_log(path: Path) -> str:
    """The final answer a run actually wrote. The event log is the only
    source: an evaluation report holds grades and metrics, not a second
    copy of the answer text."""
    return next(
        (
            str(e.payload.get("final") or "")
            for e in reversed(read_log(path))
            if e.kind == "session_finished"
        ),
        "",
    )


def trace_from_log(path: Path) -> str:
    """A terminal overview of the same log, for the optional trace-fed
    review. It is a view, so feeding it to a judge adds no new facts."""
    return render_terminal(derive_spans(read_log(path), session_id=path.stem))


@dataclass(frozen=True)
class AnswerCase:
    """One (answer, truth) pair handed to a judge. key is unique across
    repeats of the same question, so a batch can contain both a correct
    and a wrong answer to one question."""

    key: str
    task: EvalTask
    answer: str
    truth: bool
    trace_text: str


def answer_cases(
    report: EvalReport,
    sessions_root: Path,
    *,
    repeats: Sequence[int] = (0, 1),
    limit: int | None = None,
) -> tuple[AnswerCase, ...]:
    """Build the review batch from recorded runs. Truth comes from the
    execution grade already in TrialResult; the answer and the trace
    come from the session log."""
    store = SessionStore(sessions_root / report.config.name)
    tasks = {t.qid: t for t in report.tasks}
    cases: list[AnswerCase] = []
    for trial in report.trials:
        if trial.repeat not in repeats:
            continue
        path = store.path(trial.session_id)
        cases.append(
            AnswerCase(
                key=f"{trial.qid}.r{trial.repeat}",
                task=replace(tasks[trial.qid], qid=f"{trial.qid}.r{trial.repeat}"),
                answer=answer_from_log(path),
                truth=trial.ok,
                trace_text=trace_from_log(path),
            )
        )
        if limit is not None and len(cases) >= limit:
            break
    return tuple(cases)


__all__ = [
    "AnswerCase",
    "answer_cases",
    "answer_from_log",
    "trace_from_log",
    "Agreement",
    "Bias",
    "CONTEXT_POLICIES",
    "ContextPolicy",
    "CostLatencyReport",
    "DEFAULT_BUDGET",
    "EvalConfig",
    "EvalDataError",
    "EvalReport",
    "EvalTask",
    "HarnessEval",
    "JUDGE_PROMPT",
    "JUDGE_SYSTEM",
    "JudgeMode",
    "JudgeVerdict",
    "LLMJudge",
    "MetricSummary",
    "PoolIsolation",
    "PoolOverlapError",
    "RunMetrics",
    "ScoreRow",
    "ScriptedJudgeModel",
    "TASK_KINDS",
    "TaskKind",
    "TrialResult",
    "assert_disjoint_pools",
    "compare_judgments",
    "load_eval_tasks",
    "load_reference_pool",
    "metrics_from_events",
    "metrics_from_log",
    "parse_verdict",
    "pass_at_k",
    "pass_curve",
    "render_scorecard",
    "render_table",
    "scorecard_rows",
    "truth_from_trials",
]
