"""Subagents: outsource the dirty work, receive only the envelope.

The plan of the previous chapter cut a task into steps, but every step
still ran in a session whose conclusions had to travel through prompts —
the executor was isolated per step, yet the task's context economics
were still one budget. An exploration step is the extreme case: the
schema dumps and sample rows it needs to read are worthless to the
answer, and in a shared session they ride along for the rest of the
task, pricing out the turns that matter.

The subagent is the honest fix: a whole session of its own (own log,
own budget, own tool face), whose entire trajectory stays in that log,
and whose only crossing back to the main line is an envelope — a
summary, the artifacts worth keeping, and a self-reported confidence.
Isolation is what is bought; intelligence is not. What isolation costs
is the handoff: everything the envelope fails to carry is lost to the
main line, and every envelope is one agent's unverified word until the
main line re-runs a sample of it against the database.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from agentdatum.agent import Agent, AgentRun
from agentdatum.budget import Budget
from agentdatum.golden import FULL_RESULT_ROWS
from agentdatum.messages import ToolRejected
from agentdatum.model import AgentModel
from agentdatum.session import SessionStore
from agentdatum.tools import ToolRegistry, ToolSpec, schema_from_hints

Status = Literal["ok", "wrong_result", "sql_error", "no_sql", "refusal_fail"]

SUBAGENT_BODY = """你是数据探查子代理，负责一个小范围的探查任务。
需要表结构时先调用 get_schema，抽样查看数据时调用 run_sql。
结束后先写结论摘要（3 句以内：发现了什么列、单位如何、有何例外），
再单独输出一个 ```json 围栏，形如：
{"artifacts": [{"kind": "sql", "sql": "关键查询",
"rows": [["值1", "值2"]]}], "confidence": 0.9}
rows 是该 SQL 在库上实际执行的前几行结果（全部写成字符串），供主线抽验；
confidence 是你对本条结论的自评置信（0 到 1）。"""


def explore_goal(group: tuple[str, ...]) -> str:
    return (
        f"探查表组 {group}：找出与金额、支付/退款状态、时间相关的列，"
        "注明每列的单位与取值形态；如有口径例外（单位不一致、状态值多变体）"
        "必须写进摘要。"
    )


# ---------------------------------------------------------------------------
# The envelope: what crosses the boundary
# ---------------------------------------------------------------------------


ArtifactKind = Literal["sql", "note"]


@dataclass(frozen=True)
class Artifact:
    """One thing worth keeping from a subagent's trajectory. A sql
    artifact carries the rows its author claims it returns — the claim
    the main line can check by re-running; a note carries a fact in
    words and asks for no execution."""

    kind: ArtifactKind
    content: str
    claimed_rows: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class Envelope:
    """The whole crossing from a subagent's world to the main line.

    summary is the conclusion in the sub's own words; artifacts are the
    pieces that survive on their own; self_reported_confidence is the
    sub's own guess at its reliability — a report about the reporter,
    not a score anyone verified. stopped mirrors the sub-run's stop
    reason so a failed exploration arrives honestly; session_id points
    into the log where the full trajectory still lives; tokens is what
    the sub-run billed (None when the main line stopped waiting before
    the sub finished).
    """

    goal: str
    summary: str
    artifacts: tuple[Artifact, ...] = ()
    self_reported_confidence: float | None = None
    stopped: str = "answered"
    session_id: str = ""
    tokens: int | None = None


def _parse_manifest(text: str) -> tuple[str, tuple[Artifact, ...], float | None]:
    """Split a sub's final reply into (summary, artifacts, confidence).

    The manifest is the last ```json block, the same convention the
    planner's plan JSON follows; everything before it is the summary.
    A reply without a manifest is still an envelope — empty artifacts
    and no confidence — because a budget-exhausted sub has no final
    text at all and must still report its stop honestly.
    """
    blocks = re.findall(r"```json\s*(.*?)```", text or "", flags=re.DOTALL)
    if not blocks:
        return text.strip(), (), None
    manifest = blocks[-1]
    summary = text[: text.rfind("```json")].strip()
    try:
        data = json.loads(manifest)
        artifacts = tuple(
            Artifact(
                kind=str(item.get("kind", "sql")),
                content=str(item.get("sql") or item.get("note") or ""),
                claimed_rows=tuple(
                    tuple(str(v) for v in row) for row in item.get("rows", [])
                ),
            )
            for item in data.get("artifacts", [])
        )
        confidence = data.get("confidence")
        confidence = float(confidence) if confidence is not None else None
    except (ValueError, TypeError):
        # A malformed manifest degrades to what needs no parsing.
        return text.strip(), (), None
    return summary, artifacts, confidence


def pack_envelope(goal: str, run: AgentRun) -> Envelope:
    summary, artifacts, confidence = _parse_manifest(run.final or "")
    tokens = run.usage.input_tokens + run.usage.output_tokens
    return Envelope(
        goal=goal,
        summary=summary,
        artifacts=artifacts,
        self_reported_confidence=confidence,
        stopped=run.stopped,
        session_id=run.session_id,
        tokens=tokens,
    )


# ---------------------------------------------------------------------------
# Spawn: an own-everything session per goal
# ---------------------------------------------------------------------------


class SubagentSpawner:
    """Creates subagent handles. The spawner holds what every sub needs
    (model, the tool registry it is subsetting, the session store); each
    spawn fixes what makes this sub different — the goal, its tool face,
    its budget, its session id."""

    def __init__(
        self,
        model: AgentModel,
        tools: ToolRegistry,
        store: SessionStore,
        *,
        system_body: str = SUBAGENT_BODY,
        clock: Callable[[], object] | None = None,
    ) -> None:
        self._model = model
        self._tools = tools
        self._store = store
        self._system_body = system_body
        self._clock = clock

    @property
    def face(self) -> ToolRegistry:
        """The exact registry every spawned sub will see (or subset).
        ch29's tool-face check reads this instead of guessing the child
        list from a constant that lives in a different module."""
        return self._tools

    def spawn(
        self,
        goal: str,
        *,
        tools: tuple[str, ...] | None = None,
        budget: Budget | None = None,
        session_id: str | None = None,
        qid: str | None = None,
        system_body: str | None = None,
    ) -> SubagentHandle:
        face = self._tools.subset(tools) if tools is not None else self._tools
        return SubagentHandle(
            self._model,
            face,
            self._store,
            goal,
            qid=qid,
            session_id=session_id or f"sub-{uuid.uuid4().hex[:8]}",
            budget=budget or Budget(),
            system_body=system_body or self._system_body,
            clock=self._clock,
        )


class SubagentHandle:
    """One spawned task. Everything it needs to run was fixed at spawn
    time; run() is its whole life. The trajectory it writes stays in its
    own session log — the main line never sees it — and only the packed
    envelope crosses back."""

    def __init__(
        self,
        model: AgentModel,
        tools: ToolRegistry,
        store: SessionStore,
        goal: str,
        *,
        qid: str | None,
        session_id: str,
        budget: Budget,
        system_body: str = SUBAGENT_BODY,
        clock: Callable[[], object] | None = None,
    ) -> None:
        self.goal = goal
        self.session_id = session_id
        self.qid = qid
        self._model = model
        self._tools = tools
        self._store = store
        self._budget = budget
        self._system_body = system_body
        self._clock = clock

    def _build_agent(self) -> Agent:
        # No planner, no router: a sub answers its goal, it does not
        # decompose it. One agent instance steers one session's
        # lifecycle — the same rule the plan executor's steps follow.
        return Agent(
            self._model,
            self._tools,
            self._store,
            budget=self._budget,
            system_body=self._system_body,
        )

    def run(self) -> Envelope:
        run = self._build_agent().answer(
            self.goal,
            qid=self.qid,
            session_id=self.session_id,
            clock=self._clock,
        )
        return pack_envelope(self.goal, run)

    async def run_async(self) -> Envelope:
        run = await self._build_agent().answer_async(
            self.goal,
            qid=self.qid,
            session_id=self.session_id,
            clock=self._clock,
        )
        return pack_envelope(self.goal, run)


# ---------------------------------------------------------------------------
# Fan-out: many subs, one gather
# ---------------------------------------------------------------------------


def render_envelopes(envelopes: Sequence[Envelope]) -> str:
    """The envelopes as one text block — the shape in which a fan-out's
    results ride back into whatever consumes them: a prompt, or a
    tool_result. Provenance (stopped, self-reported confidence) rides
    along so the consumer knows what it is reading."""
    lines = []
    for i, env in enumerate(envelopes, 1):
        head = f"[结果包{i} stopped={env.stopped}"
        if env.self_reported_confidence is not None:
            head += f" 自报置信={env.self_reported_confidence}"
        lines.append(head + "]")
        lines.append(env.summary)
        for a in env.artifacts:
            if a.kind == "sql":
                lines.append(f"关键查询：{a.content}")
        lines.append("")
    return "\n".join(lines).rstrip()


async def fan_out(
    spawner: SubagentSpawner,
    goals: Sequence[str],
    *,
    concurrency: int = 3,
    timeout_s: float | None = None,
    budget: Budget | None = None,
    sid_prefix: str = "",
    qid_prefix: str | None = None,
) -> list[Envelope]:
    """Run one subagent per goal and gather the envelopes, in goal order.

    Exploration is waiting — the model call, the query — so running the
    subs concurrently is throughput the event loop gives away. The
    semaphore caps how many wait at once; the per-task timeout bounds the
    main line's patience. A timeout gives up the waiting, not the
    thread: the abandoned sub may still finish and write its log, which
    is why its envelope reports tokens as unknown rather than zero.
    """
    gate = asyncio.Semaphore(max(1, concurrency))

    async def one(index: int, goal: str) -> Envelope:
        handle = spawner.spawn(
            goal,
            budget=budget,
            session_id=f"{sid_prefix}g{index + 1}",
            qid=f"{qid_prefix}.g{index + 1}" if qid_prefix else None,
        )

        async with gate:
            if timeout_s is None:
                return await handle.run_async()
            try:
                async with asyncio.timeout(timeout_s):
                    return await handle.run_async()
            except TimeoutError:
                return Envelope(
                    goal=goal,
                    summary=(
                        f"等待超过 {timeout_s}s，主线放弃等待；"
                        "子会话可能仍在后台完成并写入日志。"
                    ),
                    stopped="timeout",
                    session_id=handle.session_id,
                    tokens=None,
                )

    return list(await asyncio.gather(*(one(i, g) for i, g in enumerate(goals))))


# ---------------------------------------------------------------------------
# Verification: sample the envelope against the database
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArtifactCheck:
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class VerificationReport:
    """What a sample of one envelope actually showed. checked counts the
    sql artifacts re-run; mismatches lists the ones whose claimed rows
    the database did not return."""

    checked: int
    total_sql: int
    sampled: tuple[Artifact, ...]
    mismatches: tuple[tuple[Artifact, ArtifactCheck], ...] = ()

    @property
    def clean(self) -> bool:
        return not self.mismatches


def _rows_key(rows) -> tuple:
    return tuple(sorted(tuple(str(v) for v in row) for row in rows))


def verify_envelope(
    envelope: Envelope,
    connector: object,
    *,
    sample_ratio: float = 0.5,
) -> VerificationReport:
    """Re-run a sample of the envelope's sql artifacts and compare the
    claimed rows against what the connector's engine returns. Statements
    are authored in that engine's dialect; row caps do not apply — the
    claim is about which rows exist, so a truncated re-run would
    under-report and fail an honest envelope.

    Sampling, not the full set: verifying everything hauls the whole
    exploration back into the main line's budget and unbuys the
    isolation. The sample is the first ceil(ratio * n) sql artifacts —
    deterministic, so the same envelope always verifies the same way.
    Rows compare as multisets of stringified values, the judge's own
    caliber: the claim is about which rows exist, not about their order.
    """
    sqls = [a for a in envelope.artifacts if a.kind == "sql" and a.content.strip()]
    if sample_ratio <= 0 or not sqls:
        return VerificationReport(0, len(sqls), ())
    if sample_ratio >= 1:
        n = len(sqls)
    else:
        n = min(len(sqls), math.ceil(len(sqls) * sample_ratio))
    sampled = tuple(sqls[:n])
    mismatches: list[tuple[Artifact, ArtifactCheck]] = []
    for artifact in sampled:
        try:
            actual = connector.execute(artifact.content, row_cap=FULL_RESULT_ROWS).rows
        except Exception as exc:  # the connector classifies its own failures
            mismatches.append(
                (
                    artifact,
                    ArtifactCheck(
                        False, f"sql_error: {str(exc).splitlines()[0][:120]}"
                    ),
                )
            )
            continue
        if _rows_key(actual) != _rows_key(artifact.claimed_rows):
            first_actual = ", ".join(str(v) for v in actual[0]) if actual else ""
            first_claimed = (
                ", ".join(artifact.claimed_rows[0]) if artifact.claimed_rows else ""
            )
            mismatches.append(
                (
                    artifact,
                    ArtifactCheck(
                        False,
                        f"首行不符：库返回 {first_actual or '（无行）'}，"
                        f"结果包声称 {first_claimed or '（无行）'}",
                    ),
                )
            )
    return VerificationReport(len(sampled), len(sqls), sampled, tuple(mismatches))


# ---------------------------------------------------------------------------
# The spawn button as a tool: the main loop's model decides the fan-out
# ---------------------------------------------------------------------------


DISPATCH_DESCRIPTION = (
    "派子 agent 并发探查数据库：每个目标一个子 agent，独立会话与预算，"
    "各自交回结果包（结论摘要、关键查询与其声称的执行结果、自评置信）。"
    "适用：探索型工作——扫描多组表找口径相关的列、抽样查看多组数据、"
    "逐表核对单位与取值形态；不适用：已知单表的结构（直接 get_schema）、"
    "单条查询能回答的问题（直接 run_sql）。goals 一次给全，子 agent 并发执行，"
    "超时各自放弃等待。结果包的声称未经主线验证，关键产物需另行核对。"
)


def make_dispatch_tool(
    spawner: SubagentSpawner,
    *,
    sub_budget: Budget | None = None,
    concurrency: int = 3,
    timeout_s: float = 300.0,
    sid_prefix: str = "sub.",
    qid_prefix: str | None = None,
) -> tuple[ToolSpec, object]:
    """The fan-out as one tool on the main loop's face.

    Everything before this point had the orchestrator decide when to
    fan out and what to explore — demo code, skill prose. Registering
    the spawn as a tool moves that decision into the model's tool
    choice: it reads the when-to-use text and calls or doesn't. The
    tool_result is the rendered envelopes, one text block per fan-out —
    the same single-message crossing a finished sub stands for.

    qid labeling is positional per call (g1, g2, …): a scripted main
    turn decides the fan-out, the subs it names still replay by qid.
    The call counter goes into the session names only — a second call
    under the same qid_prefix continues the scripted sub sequences.
    """
    seq = 0

    def dispatch_subagents(goals: list[str]) -> str:
        nonlocal seq
        if not goals:
            raise ToolRejected(
                "没有派发任何目标",
                "在 goals 里给出至少一个探查目标，每个目标一句话",
            )
        seq += 1
        envelopes = asyncio.run(
            fan_out(
                spawner,
                goals,
                concurrency=concurrency,
                timeout_s=timeout_s,
                budget=sub_budget,
                sid_prefix=f"{sid_prefix}{seq:02d}.",
                qid_prefix=qid_prefix,
            )
        )
        return render_envelopes(envelopes)

    spec = ToolSpec(
        name="dispatch_subagents",
        description=DISPATCH_DESCRIPTION,
        input_schema=schema_from_hints(
            dispatch_subagents,
            descriptions={
                "goals": {"description": "探查目标列表，每个目标一句话，一次给全"}
            },
        ),
    )
    return spec, dispatch_subagents


__all__ = [
    "Artifact",
    "ArtifactCheck",
    "ArtifactKind",
    "DISPATCH_DESCRIPTION",
    "Envelope",
    "SubagentHandle",
    "SubagentSpawner",
    "SUBAGENT_BODY",
    "VerificationReport",
    "explore_goal",
    "fan_out",
    "make_dispatch_tool",
    "pack_envelope",
    "render_envelopes",
    "verify_envelope",
]
