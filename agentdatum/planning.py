"""Planning: the plan is data; execution walks it.

A multi-step question asked of the bare loop drifts: the second step
builds on whatever the first step happened to produce, nobody checked
whether that satisfies the second step's premise, and the first step's
raw tool output rides along in the context for the rest of the task.
The fix is not "think first" — a plan written as prose cannot be
checked, tracked, or redone. The fix is a plan that is a value: steps
with ids, dependencies, and acceptance conditions; a planner that
produces it under a schema and re-answers once when the structure is
wrong; an executor that walks the dependency order, runs each step as
its own small budgeted loop, and passes between steps only what the
next step needs — the finished answers, never the raw dumps.

Failure is expected and local. A step that exhausts its sub-budget
fails the step, not the task: the planner rewrites the failed step and
its descendants while the finished ancestors keep their results. When
an observation invalidates the plan's premise itself, the rewrite is
full — and the executor pays for that honestly by running everything
that is not yet finished again.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from agentdatum.budget import Budget
from agentdatum.messages import Message
from agentdatum.model import AgentModel

ReplanMode = Literal["local", "full"]


# ---------------------------------------------------------------------------
# The plan: steps, dependencies, acceptance
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    """One unit of work: a goal the mini-loop pursues, the premise it
    must leave behind (acceptance), the tool it is expected to live on
    (tool_hint), and the steps it builds on (depends_on)."""

    id: str
    goal: str
    acceptance: str
    depends_on: tuple[str, ...] = ()
    tool_hint: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "goal": self.goal,
            "acceptance": self.acceptance,
            "depends_on": list(self.depends_on),
            "tool_hint": self.tool_hint,
        }

    @classmethod
    def from_dict(cls, rec: dict) -> Step:
        return cls(
            # A model may omit a field. Absence is a structural violation
            # for validate_plan to report (and for make_plan to correct),
            # not a KeyError that kills the run before the door is reached.
            id=str(rec.get("id", "")),
            goal=str(rec.get("goal", "")),
            acceptance=str(rec.get("acceptance", "")),
            depends_on=tuple(str(d) for d in rec.get("depends_on", ())),
            tool_hint=str(rec.get("tool_hint", "")),
        )


@dataclass(frozen=True)
class Plan:
    """An ordered step list plus a version. Order is authorial intent;
    execution order is derived from dependencies."""

    steps: tuple[Step, ...]
    version: int = 1
    created_by: str = "model"

    def step(self, step_id: str) -> Step:
        return next(s for s in self.steps if s.id == step_id)

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "created_by": self.created_by,
            "steps": [s.to_dict() for s in self.steps],
        }

    @classmethod
    def from_dict(cls, rec: dict) -> Plan:
        return cls(
            steps=tuple(Step.from_dict(s) for s in rec["steps"]),
            version=int(rec.get("version", 1)),
            created_by=str(rec.get("created_by", "model")),
        )


def validate_plan(plan: Plan) -> list[str]:
    """Structural violations, each written to be fed back: the id at
    fault and what is wrong with it. Ch07's door rule on a new surface
    — the plan is a contract between the planner and the executor, and
    a rejection the planner can read is one it can correct."""
    if not plan.steps:
        return ["plan: 至少需要一个步骤"]
    violations: list[str] = []
    ids = [s.id for s in plan.steps]
    if len(set(ids)) != len(ids):
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        violations.append(f"plan: 步骤 id 重复 {duplicates}")
    for s in plan.steps:
        if not s.id.strip():
            violations.append("step: id 不能为空")
        if not s.goal.strip():
            violations.append(f"step {s.id}: goal 不能为空")
        if not s.acceptance.strip():
            violations.append(
                f"step {s.id}: acceptance 不能为空——下一步要以前提为食，前提必须写下来"
            )
    known = set(ids)
    missing = False
    for s in plan.steps:
        for dep in s.depends_on:
            if dep not in known:
                violations.append(f"step {s.id}: 依赖了不存在的步骤 {dep!r}")
                missing = True
    # An unplaceable dependency already makes the order impossible; a
    # cycle report on top of it would be noise about the same failure.
    if not missing and not topological_order(plan):
        violations.append("plan: 依赖关系成环，无法排出执行顺序")
    return violations


def topological_order(plan: Plan) -> list[Step] | None:
    """Kahn's algorithm by repeated sweep: each pass takes the steps
    whose dependencies are all placed, in the plan's own order. Stable
    and deterministic; None when a cycle leaves steps unplaced."""
    placed: list[Step] = []
    done: set[str] = set()
    remaining = list(plan.steps)
    while remaining:
        ready = [s for s in remaining if set(s.depends_on) <= done]
        if not ready:
            return None
        placed.extend(ready)
        done |= {s.id for s in ready}
        remaining = [s for s in remaining if s.id not in done]
    return placed


def descendants(plan: Plan, step_id: str) -> set[str]:
    """Transitive dependents: the subtree a local replan owns."""
    children: dict[str, set[str]] = {s.id: set() for s in plan.steps}
    for s in plan.steps:
        for dep in s.depends_on:
            children.setdefault(dep, set()).add(s.id)
    seen: set[str] = set()
    frontier = [step_id]
    while frontier:
        current = frontier.pop()
        for child in children.get(current, ()):
            if child not in seen:
                seen.add(child)
                frontier.append(child)
    return seen


# ---------------------------------------------------------------------------
# The planner: a model call under a schema, corrected once
# ---------------------------------------------------------------------------

PLAN_SYSTEM = (
    "你是数据任务的规划器。把一个多步分析问题拆解为可执行的计划。\n"
    '输出 JSON：{"steps": [{"id": "s1", "goal": "…", '
    '"acceptance": "…", "depends_on": [], "tool_hint": "run_sql"}]}。\n'
    "要求：\n"
    "- 步骤 id 用 s1、s2……goal 写要算什么，一句话、可独立执行；\n"
    "- acceptance 写这一步完成时必须成立的前提（下一步要吃的结论），"
    "如「得到各类目的销量排名」；\n"
    "- depends_on 列出本步依赖的步骤 id；最后一步汇总作答，依赖所有前置；\n"
    "- 控制在 2 到 4 步。分析类问题按「整体指标 → 分组拆解 → 汇总结论」"
    "组织，同类的多个维度合并到一步，不要每个维度单列一步；\n"
    "- 单条 SQL 能直接回答的问题不要拆步；只输出 JSON。"
)

REPLAN_SYSTEM = (
    "你是数据任务的规划器。一份计划在执行中失败，需要重写失败的部分。\n"
    "输入：原计划、失败的步骤、失败时的观察、已成功步骤及其结论。\n"
    "输出同计划 schema 的 JSON（新的 version 已由调用方处理，不必写）。\n"
    "要求：保留仍然成立的步骤与 id；改写失败的路径；"
    "若观察推翻了计划前提，重排全部未完成步骤。只输出 JSON。"
)


class PlanInvalidError(Exception):
    """The planner's answer failed schema validation twice."""


class Planner(Protocol):
    def make_plan(self, question: str, *, qid: str | None = None) -> Plan: ...

    def replan(
        self,
        plan: Plan,
        failed: Step,
        observation: str,
        *,
        mode: ReplanMode = "local",
        done: dict[str, str] | None = None,
        qid: str | None = None,
    ) -> Plan: ...


def _parse_plan_json(text: str) -> Plan:
    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.DOTALL)
    data = json.loads(body)
    return Plan.from_dict({"steps": data["steps"]})


def _render_for_planner(plan: Plan, done: dict[str, str]) -> str:
    lines = []
    for s in plan.steps:
        head = f"{s.id}: {s.goal}"
        if s.acceptance:
            head += f"（验收：{s.acceptance}）"
        if s.id in done:
            head += f"\n  已完成，结论：{done[s.id]}"
        lines.append(head)
    return "\n".join(lines)


class ModelPlanner:
    """Plans ride the same adapter as the loop. A structurally invalid
    plan is re-asked exactly once with the violations listed — one
    correction round, then the planner gives up loudly."""

    max_attempts = 2

    def __init__(self, model: AgentModel) -> None:
        self._model = model

    def _ask(self, system: str, user: str, *, qid: str | None = None) -> Plan:
        reply = self._model.ask_turn(
            [
                Message("system", text=system),
                Message("user", text=user),
            ],
            [],
            qid=qid,
        )
        return _parse_plan_json(reply.text)

    def make_plan(self, question: str, *, qid: str | None = None) -> Plan:
        attempts = 0
        violations: list[str] = []
        while attempts < self.max_attempts:
            attempts += 1
            feedback = (
                "\n上一版计划的结构问题（逐条修正）：\n"
                + "\n".join(f"- {v}" for v in violations)
                + "\n请重新输出完整计划。"
                if violations
                else ""
            )
            plan = self._ask(
                PLAN_SYSTEM,
                f"问题：{question}\n请给出计划。{feedback}",
                qid=qid,
            )
            violations = validate_plan(plan)
            if not violations:
                return plan
        raise PlanInvalidError("; ".join(violations))

    def replan(
        self,
        plan: Plan,
        failed: Step,
        observation: str,
        *,
        mode: ReplanMode = "local",
        done: dict[str, str] | None = None,
        qid: str | None = None,
    ) -> Plan:
        done = done or {}
        scope = (
            f"只重写步骤 {failed.id} 及其后续依赖步骤；已完成步骤保持原 id 与结论可用。"
            if mode == "local"
            else "观察推翻了计划前提：重排所有未完成步骤。"
        )
        user = (
            f"原计划：\n{_render_for_planner(plan, done)}\n\n"
            f"失败步骤：{failed.id}（{failed.goal}）\n"
            f"失败观察：{observation}\n\n{scope}"
        )
        original = {step.id: step for step in plan.steps}
        violations: list[str] = []
        attempts = 0
        while attempts < self.max_attempts:
            attempts += 1
            feedback = (
                "\n上一版重写的结构问题（逐条修正）：\n"
                + "\n".join(f"- {v}" for v in violations)
                + "\n请重新输出完整计划。"
                if violations
                else ""
            )
            raw = self._ask(REPLAN_SYSTEM, user + feedback, qid=qid)
            # A rewrite often restates only the id of a kept step. Fill
            # its premise from the original plan instead of rejecting a
            # structurally sound rewrite over an omitted copy.
            steps = tuple(
                replace(
                    step,
                    goal=step.goal or original.get(step.id, step).goal,
                    acceptance=step.acceptance
                    or original.get(step.id, step).acceptance,
                    tool_hint=step.tool_hint or original.get(step.id, step).tool_hint,
                )
                for step in raw.steps
            )
            rewritten = Plan(
                steps=steps,
                version=plan.version + 1,
                created_by=plan.created_by,
            )
            violations = validate_plan(rewritten)
            if not violations:
                return rewritten
        raise PlanInvalidError("; ".join(violations))


class ScriptedPlanner:
    """Authored plans served in order — the mechanism track's stand-in.
    make_plan serves from `plans`, replan from `replans`; both count
    calls so tests can prove kept steps were not re-planned."""

    def __init__(
        self,
        plans: list[Plan] | None = None,
        replans: list[Plan] | None = None,
    ) -> None:
        self._plans = list(plans or [])
        self._replans = list(replans or [])
        self.plan_calls = 0
        self.replan_calls = 0

    def make_plan(self, question: str, *, qid: str | None = None) -> Plan:
        if not self._plans:
            raise ValueError("scripted plans exhausted")
        self.plan_calls += 1
        return self._plans.pop(0)

    def replan(
        self,
        plan: Plan,
        failed: Step,
        observation: str,
        *,
        mode: ReplanMode = "local",
        done: dict[str, str] | None = None,
        qid: str | None = None,
    ) -> Plan:
        if not self._replans:
            raise ValueError("scripted replans exhausted")
        self.replan_calls += 1
        raw = self._replans.pop(0)
        return Plan(
            steps=raw.steps, version=plan.version + 1, created_by=plan.created_by
        )


# ---------------------------------------------------------------------------
# Execution: walk the order, one small loop per step
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StepResult:
    step_id: str
    ok: bool
    stopped: str
    answer: str | None
    tokens: int


@dataclass(frozen=True)
class PlanOutcome:
    stopped: Literal["answered", "plan_failed"]
    final: str | None
    steps: tuple[StepResult, ...]
    replans: tuple[dict, ...]
    tokens: int


def step_prompt(question: str, plan: Plan, step: Step, answers: dict[str, str]) -> str:
    """What one step's mini-loop sees: the task, the plan skeleton, its
    own goal and acceptance, and the finished answers of its
    dependencies. The dependency answers are the summary; the raw tool
    output behind them never crosses a step boundary."""
    lines = [f"总任务：{question}", "", "计划："]
    for s in plan.steps:
        mark = "✓" if s.id in answers else " "
        lines.append(f" {mark} {s.id}. {s.goal}")
    lines.append("")
    lines.append(f"本步目标：{step.goal}")
    if step.tool_hint:
        lines.append(f"预期工具：{step.tool_hint}")
    lines.append(f"验收条件：{step.acceptance}")
    deps = [d for d in step.depends_on if d in answers]
    if deps:
        lines.append("")
        lines.append("前置步骤的结论（直接引用，不要重新计算）：")
        for dep in deps:
            lines.append(f"[{dep}] {answers[dep]}")
    return "\n".join(lines)


def sub_budget(total: Budget, n_steps: int) -> Budget:
    """One step's share: the task budget split evenly over the plan.
    A step that cannot fit its share fails the step, and the executor
    reports — the task's total ceiling stays the task's own."""
    n = max(1, n_steps)
    return Budget(
        # Two turns is not enough for a step to look at the contract,
        # run a query and answer. Keep every step viable even when the
        # planner returns more steps than the task budget would suggest.
        max_turns=max(6, total.max_turns // n),
        max_tokens=max(3000, total.max_tokens // n),
        max_tool_calls=max(2, total.max_tool_calls // n),
        wall_clock_s=total.wall_clock_s,
    )


def execute_plan(
    runner,
    plan: Plan,
    *,
    question: str,
    budget: Budget,
    max_replans: int = 1,
    replan_mode: ReplanMode = "local",
    planner: Planner | None = None,
    on_replan: Callable[[dict], None] | None = None,
    resume: Mapping[str, str] | None = None,
    on_step: Callable[[dict], None] | None = None,
) -> PlanOutcome:
    """Walk the plan. `runner(step, prompt, budget) -> StepResult` is
    the step loop (an agent answer call); everything here is order,
    bookkeeping, and the replan policy.

    The topo order is recomputed every pass so a rewritten step list
    is walked on its own merits. A failed step triggers at most
    `max_replans` rewrites; beyond that the plan fails loudly with the
    stuck step named.

    `resume` seeds the finished answers from a ch25 checkpoint. Steps
    already in that mapping are skipped, so a resumed run pays only for
    the steps it has not finished. Neither argument changes the walk
    when omitted, which keeps every earlier chapter's plan trajectory
    reproducible; `on_step` exists so the host can write one boundary
    event per finished step without the executor knowing about logs."""
    answers: dict[str, str] = dict(resume or {})
    results: list[StepResult] = []
    replans: list[dict] = []
    replans_used = 0
    current = plan
    while True:
        order = topological_order(current)
        if order is None:  # validated plans never land here
            raise PlanInvalidError("plan became cyclic")
        progressed = False
        for step in order:
            if step.id in answers:
                continue
            result = runner(
                step,
                step_prompt(question, current, step, answers),
                sub_budget(budget, len(current.steps)),
            )
            results.append(result)
            if result.ok:
                answers[step.id] = result.answer or ""
                if on_step is not None:
                    on_step({"step_id": step.id, "answer": answers[step.id]})
            else:
                if planner is None or replans_used >= max_replans:
                    return _failed(results, replans)
                observation = f"stopped={result.stopped}"
                if result.answer:
                    observation += f"；观察：{result.answer[:200]}"
                rewritten = planner.replan(
                    current,
                    step,
                    observation,
                    mode=replan_mode,
                    done=dict(answers),
                )
                replans.append(
                    {
                        "failed_step": step.id,
                        "observation": observation,
                        "mode": replan_mode,
                        "kept": sorted(answers),
                        "rewritten": [
                            s.id for s in rewritten.steps if s.id not in answers
                        ],
                        "version": rewritten.version,
                    }
                )
                replans_used += 1
                if on_replan is not None:
                    on_replan(replans[-1])
                current = rewritten
                progressed = True
                break
        if not progressed:
            break
    final_step = order[-1] if order else None
    final = answers.get(final_step.id) if final_step else None
    return PlanOutcome(
        stopped="answered",
        final=final,
        steps=tuple(results),
        replans=tuple(replans),
        tokens=sum(r.tokens for r in results),
    )


def _failed(results: list[StepResult], replans: list[dict]) -> PlanOutcome:
    return PlanOutcome(
        stopped="plan_failed",
        final=None,
        steps=tuple(results),
        replans=tuple(replans),
        tokens=sum(r.tokens for r in results),
    )


# ---------------------------------------------------------------------------
# Routing: which questions deserve a plan
# ---------------------------------------------------------------------------

MULTI_STEP_MARKERS = (
    "对比",
    "相比",
    "排名",
    "占比",
    "走势",
    "细分",
    "各",
    "拆分",
    "最",
)


class TaskRouter(Protocol):
    def is_multi_step(self, question: str, *, qid: str | None = None) -> bool: ...


class RuleRouter:
    """Legacy keyword fallback, kept for scripted/offline callers that
    have no model to ask. It is deliberately *not* the service default
    any more: a word list cannot see "分析最近的营销状况" or
    "查完再出一份报告", which are the tasks people actually bring. The
    qid is accepted for protocol parity and ignored."""

    def __init__(self, markers: tuple[str, ...] = MULTI_STEP_MARKERS) -> None:
        self._markers = markers
        self.last_reason = ""
        self.last_source = "rule"

    def is_multi_step(self, question: str, *, qid: str | None = None) -> bool:
        hit = next((m for m in self._markers if m in question), "")
        self.last_reason = f"关键词 {hit!r}" if hit else "未命中关键词（兜底判为单步）"
        return bool(hit)


# The lane is a semantic decision, not a word match. The vocabulary
# comes from the task, not from a list of markers: "分析最近的营销状况"
# and "查出来再出一份报告" are multi-step for entirely different reasons
# than "对比" is, and a keyword table cannot see either of them. This
# prompt mirrors the shape of claude-code's EnterPlanMode guidance —
# say when to plan, when not to, and make the model choose with reasons.
ROUTE_SYSTEM = (
    "你是执行方式判定器。判断一个数据任务应该走「多步规划」还是「单步直答」。\n"
    "按任务的语义判断，不要只看是否出现某个关键词。\n\n"
    "走多步规划，当任务符合任一条件：\n"
    "1. 需要先取数、再基于结果做分析、解读、归因或形成结论/报告；\n"
    "2. 包含两个及以上需要先后完成的子目标（先查明细再算汇总、先探查再计算、"
    "先给结果再做对比）；\n"
    "3. 要求产出一份分析、报告、诊断、建议或复盘，而不只是给出数字；\n"
    "4. 需要跨口径、跨表或跨时间段综合，中间结论会被后续步骤使用；\n"
    "5. 需求本身需要拆解才能回答（例如「看看最近营销怎么样」）。\n\n"
    "单步直答，仅当：一条查询就能给出用户要的全部内容，"
    "例如单个指标的取值、按某维度直接聚合、列出字段或取值。\n\n"
    "拿不准时优先多步：漏判会让任务半途而废，多判只是多一次规划。\n"
    '输出 JSON：{"multi": true, "reason": "一句话理由"} 或 '
    '{"multi": false, "reason": "一句话理由"}。只输出 JSON。'
)

# Forced lane from the caller; "auto" asks the model. A forced value
# skips the classification call entirely — no token spent deciding what
# the caller already decided.
Lane = Literal["auto", "plan", "single"]


class ModelRouter:
    """One model call decides the lane from the task's meaning.

    The router has no keyword table. Its prompt states the conditions
    for planning in the same terms claude-code gives its planning tool:
    what the task must do, not which words it happens to use. The
    decision is recorded on the instance (`last_reason`) so the session
    log can say why a question took the plan lane.
    """

    def __init__(self, model: AgentModel) -> None:
        self._model = model
        self.last_reason = ""
        self.last_source = "model"

    def is_multi_step(self, question: str, *, qid: str | None = None) -> bool:
        reply = self._model.ask_turn(
            [
                Message("system", text=ROUTE_SYSTEM),
                Message("user", text=question),
            ],
            [],
            qid=qid,
        )
        body = re.sub(
            r"^```(?:json)?\s*|\s*```$", "", reply.text.strip(), flags=re.DOTALL
        )
        decision = json.loads(body)
        self.last_reason = str(decision.get("reason", ""))[:300]
        return bool(decision.get("multi", False))


__all__ = [
    "MULTI_STEP_MARKERS",
    "ModelPlanner",
    "ModelRouter",
    "Plan",
    "PlanInvalidError",
    "Lane",
    "PlanOutcome",
    "Planner",
    "ROUTE_SYSTEM",
    "RuleRouter",
    "ScriptedPlanner",
    "Step",
    "StepResult",
    "TaskRouter",
    "descendants",
    "execute_plan",
    "step_prompt",
    "sub_budget",
    "topological_order",
    "validate_plan",
]
