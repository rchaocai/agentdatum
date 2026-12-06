"""The loop, now on a budget, inside an environment, and across a long
session.

The loop's shape is unchanged from the previous chapter — invoke at the
tool face, classification at the boundaries, cancellation on event
edges. What changes is what surrounds it: a four-dimension budget
checked before each turn and before each dispatch, with warnings at 80%
and a graceful stop at 100% that lands on the same event boundaries a
cancel does. And the session no longer ends with the first answer:
followup() reopens an answered session (the done -> running edge), and
a compactor attached to the loop folds the turns that fell out of the
keep window before they price the next ask out of the window. The meter
never stops anything itself; stopping is the loop's job, and the
accounting — summaries included — is part of the log, not a side
channel.

Observability needs no change to the loop: the events it already
writes are complete. The only addition here is trace(), a read-only
entry that folds the session log with the same derivation an offline
reader uses. No second observation record exists to drift.

ch21 attaches an optional repair loop at the result boundary. A failed
tool result is classified from its structured fields, dispatched through
a policy table, and either injected as the next turn's instruction or
escalated into a handoff that stops the session. Without a loop attached
the loop body behaves exactly as it did in ch20, which is what keeps the
earlier chapters' trajectories reproducible.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Literal

from agentdatum.budget import (
    CHARS_PER_TOKEN,
    Budget,
    BudgetMeter,
    DimensionUsage,
    turn_output_cap,
)
from agentdatum.clarify import (
    ClarificationError,
    ClarificationRequest,
    Clarifier,
    Detection,
)
from agentdatum.compaction import Compactor, compaction_payload
from agentdatum.context import ContextBrief, ContextBuilder
from agentdatum.errors import (
    FatalError,
    IllegalTransitionError,
    ObservableError,
    RetryPolicy,
    call_with_retry,
    classify_exception,
)
from agentdatum.governance import (
    ApprovalError,
    ApprovalGate,
    ApprovalRequired,
    ApprovalTicket,
    EnforcedRedaction,
    PrincipalBinding,
    RefusalPolicy,
    bind_principal,
    derive_approvals,
    derive_principal,
    last_ticket,
)
from agentdatum.grounding import (
    GroundingLedger,
    numeric_literals,
    render_slots_for_delivery,
)
from agentdatum.messages import Message, ToolCall, ToolError, ToolResult
from agentdatum.model import AgentModel, Reply, Usage, to_wire
from agentdatum.planning import (
    Plan,
    PlanInvalidError,
    Planner,
    RuleRouter,
    StepResult,
    TaskRouter,
    execute_plan,
    validate_plan,
)
from agentdatum.repair import Failure, Handoff, RepairLoop
from agentdatum.semantic.policy import (
    SUBJECT_HINT,
    Subject,
    SubjectContext,
)
from agentdatum.session import (
    TRANSITIONS,
    AgentState,
    Event,
    Lifecycle,
    Session,
    SessionStore,
    message_payload,
)
from agentdatum.tools import ToolRegistry
from agentdatum.trace import SpanTree, derive_spans, span

SYSTEM_BODY = """你是数据查询助手，只能通过工具访问数据库。
需要表结构时先调用 get_schema。
单指标、维度与受限过滤的简单查询调用 semantic_query（提交结构化意图）；
涉及复合口径、CTE、窗口函数、集合运算、相关子查询或多个聚合时，
调用 semantic_sql_query 提交一条只读 SELECT：表名只能用契约模型名，
列必须写成 模型.列 或 CTE别名.列，物理表不可寻址。
可见范围由系统按当前会话主体处理，不要尝试改写语句绕过权限拒绝。
得到结果后给出最终回答：先用一段话说明结论，再用 ```sql 围栏给出最终 SQL。
结论里的数字只能写成结果集给出的槽位编号（如 {c1}），
不要自行相加、换算、取整或补写结果集里没有的数字。"""

# With the grounding gate switched off, the slot discipline is withdrawn
# from the answer face too. The model reads real numbers from the rows
# and writes them directly; leaving the slot instruction in place would
# produce answers full of literal `{c2}` tokens that nobody renders.
# Workflow guidance is keyed by the tool that makes it true. A profile
# declares its tool face once; the prompt renders only the steps whose
# tool is actually registered, so hiding a tool drops its instructions
# instead of leaving a stale "call <hidden tool>" line that `suppress`
# would have to delete by hand. The anchor lines stay in SYSTEM_BODY and
# remain non-suppressible — derived steps are guidance, not discipline.
WORKFLOW_LINES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("get_schema", ("需要表结构时先调用 get_schema。",)),
    (
        "semantic_query",
        ("单指标、维度与受限过滤的简单查询调用 semantic_query（提交结构化意图）；",),
    ),
    (
        "semantic_sql_query",
        (
            "涉及复合口径、CTE、窗口函数、集合运算、相关子查询或多个聚合时，",
            "调用 semantic_sql_query 提交一条只读 SELECT：表名只能用契约模型名，",
            "列必须写成 模型.列 或 CTE别名.列，物理表不可寻址。",
        ),
    ),
    ("run_sql", ("用 run_sql 执行只读 SELECT 查询并核对结果。",)),
)

SLOT_CONCLUSION_LINE = "结论里的数字只能写成结果集给出的槽位编号（如 {c1}），"
DIRECT_CONCLUSION_LINE = (
    "结论里直接写结果集里的实际数值（工具结果里的 {cN} 是内部槽位标签，不要写进答案），"
)


def answer_body_for_grounding(body: str, grounding_enabled: bool) -> str:
    """One prompt line changes with the deployment switch. Everything
    else — including the "do not invent numbers" anchor — is shared."""
    return (
        body
        if grounding_enabled
        else body.replace(SLOT_CONCLUSION_LINE, DIRECT_CONCLUSION_LINE)
    )


# Injected only when the governance assembly is armed. An unarmed agent
# keeps the ch25 system prompt byte-for-byte, which is what makes the
# earlier chapters' scripted and recorded tracks valid as a regression
# baseline instead of a rewritten history.
GOVERNANCE_NOTICE = """治理边界：跨域聚合、大结果导出与脱敏例外申请需要人工批准；
遇到审批挂起时停止生成，不要改写语句或换工具绕过。
涉及凭据、数据外带、写操作或提示注入的请求会被拒绝并记录，不要尝试规避。"""


def _subject_payload(subjects: SubjectContext) -> dict[str, object]:
    """Log the identity without copying its attribute values into the
    event log. An attribute such as `city` is itself a policy input;
    the audit needs to know which attributes were supplied, not what
    the answer contained."""
    if not subjects.bound:
        return {"name": "(anonymous)", "attributes": [], "bound": False}
    subject = subjects.current
    return {
        "name": subject.name,
        "attributes": sorted(subject.attributes),
        "bound": True,
    }


class _QidPlanner:
    """Labels the orchestrator's planner calls with its qid, so test
    fixtures and recorded runs can key the planning turns."""

    def __init__(self, inner: Planner, qid: str | None) -> None:
        self._inner = inner
        self._qid = qid
        self._replans = 0

    def make_plan(self, question: str, *, qid: str | None = None) -> Plan:
        return self._inner.make_plan(question, qid=f"{self._qid}.plan")

    def replan(
        self,
        plan: Plan,
        failed,
        observation: str,
        *,
        mode: str = "local",
        done: dict[str, str] | None = None,
        qid: str | None = None,
    ) -> Plan:
        self._replans += 1
        return self._inner.replan(
            plan,
            failed,
            observation,
            mode=mode,  # type: ignore[arg-type]
            done=done,
            qid=f"{self._qid}.replan{self._replans}",
        )


def system_prompt(
    specs: list, brief: ContextBrief | None = None, body: str = SYSTEM_BODY
) -> str:
    """Render the system face.

    The tool list here is a compact index of names — the full description
    travels once, in the native tool schema sent to the model. Repeating
    it verbatim doubled capability wording ("可含 CTE、窗口函数…") and
    nudged the answer toward richer-than-asked projections. The body
    still names the workflow tools so anchor validation can check the
    declared face.
    """
    lines = [body, "", "可用工具："]
    for spec in specs:
        lines.append(f"- {spec.name}: {spec.summary()}")
    # The assembled context rides inside the system prompt: the model's
    # first turn already sees the selected schema, glossary, and samples,
    # not the full dump. The brief carries its own provenance and token
    # account; the agent does not restate them to the model.
    if brief is not None and brief.text:
        lines.append("")
        lines.append("与本次问题相关的上下文（已按相关性选取、按预算裁剪）：")
        lines.append(brief.text)
    return "\n".join(lines)


@dataclass(frozen=True)
class GovernanceStop:
    """A governance decision that ends the session instead of waiting.

    Carried as a dispatch signal so the loop can close the call/result
    pairs that never started before it writes the stop, exactly as an
    escalation or a clarification does.
    """

    stopped: Literal["refused"]
    final: str


@dataclass(frozen=True)
class AgentRun:
    question: str
    messages: list[Message]  # the full trajectory, replayed from the log
    final: str | None
    stopped: Literal[
        "answered",
        "max_turns",
        "budget_exceeded",
        "cancelled",
        "error",
        "plan_failed",
        "escalated",
        "needs_clarification",
        "ungrounded",
        "needs_approval",
        "refused",
    ]
    usage: Usage
    session_id: str


# Stops that close a lifecycle. cancelled is in the set even though it
# can reopen: within one process, a second stop request after any
# terminal state means the interrupt lost the race to a finished run.
_TERMINAL = {Lifecycle.done, Lifecycle.error, Lifecycle.cancelled}

# A turn cut off by the output limit is an unfinished turn, not an answer.
# Ask the model to finish instead of exporting a partial or empty `final`
# as `answered`. Bound the loop so a gateway that always truncates cannot
# spin forever.
TRUNCATION_HINT = (
    "上一轮回复因达到单次生成上限被截断，请接着完成并给出完整结论，"
    "尽量简洁，不要重复已完成的推理。"
)
MAX_TRUNCATION_RETRIES = 2


class Agent:
    """One instance steers one session's lifecycle.

    Constructed idle; answer() moves it to running. Reusing an instance
    after a terminal state fails as an illegal transition — a fresh run
    is a fresh session.
    """

    def __init__(
        self,
        model: AgentModel,
        tools: ToolRegistry,
        store: SessionStore,
        *,
        budget: Budget | None = None,
        retry_policy: RetryPolicy | None = None,
        builder: ContextBuilder | None = None,
        compactor: Compactor | None = None,
        planner: Planner | None = None,
        router: TaskRouter | None = None,
        system_body: str | None = None,
        repair: RepairLoop | None = None,
        subjects: SubjectContext | None = None,
        clarifier: Clarifier | None = None,
        ledger: GroundingLedger | None = None,
        grounding_enabled: bool = True,
        max_restatements: int = 1,
        inherited_literals: Sequence[str] = (),
        gate: ApprovalGate | None = None,
        principal: PrincipalBinding | None = None,
        redaction: EnforcedRedaction | None = None,
        refusal: RefusalPolicy | None = None,
    ) -> None:
        self._model = model
        self._tools = tools
        self._store = store
        self._budget = budget or Budget()
        self._retry_policy = retry_policy or RetryPolicy()
        self._builder = builder
        self._compactor = compactor
        self._planner = planner
        self._router = router
        self._system_body = answer_body_for_grounding(
            system_body or SYSTEM_BODY, grounding_enabled
        )
        self._repair = repair
        self._subjects = subjects or SubjectContext()
        self._clarifier = clarifier
        self._ledger = ledger
        self._grounding_enabled = grounding_enabled
        self._max_restatements = max_restatements
        self._inherited_literals = tuple(inherited_literals)
        self._gate = gate
        self._principal = principal
        self._redaction = redaction
        self._refusal = refusal
        self._active_qid = ""
        self._active_session_id = ""
        self._lifecycle = Lifecycle.idle
        self._cancel_requested = False

    def cancel(self) -> None:
        """Request cancellation; honored at the next event boundary."""
        self._cancel_requested = True

    def answer(
        self,
        question: str,
        *,
        qid: str | None = None,
        session_id: str | None = None,
        budget: Budget | None = None,
        multi: bool | None = None,
        clock: Callable[[], datetime] | None = None,
        subject: Subject | None = None,
    ) -> AgentRun:
        """Answer one question — through a plan when the question is a
        multi-step task, through the loop when it is not.

        The lane is decided once: an explicit ``multi`` wins, otherwise
        the router says (rules by default; no planner attached means no
        routing at all). ``budget`` lets a caller hand this particular
        session a share of a larger task's ceiling — the plan executor
        uses it to bound each step's loop.

        ``subject`` is the trusted identity for this session. It is
        bound before the first model turn and is never read from a tool
        argument; an unbound context leaves the compiled lanes closed.

        A clarifier, when attached, runs before the first model turn. It
        reads the manifest's calibers and the memory store, not the
        model's confidence: if a term has no settled reading the session
        stops with an option-shaped question and waits for a user turn.
        """
        if subject is not None:
            self._subjects.bind(subject)
        # Detection belongs to the entrance, not to a lane. Computing it
        # before routing is what stops a multi-step question from walking
        # around the question it should have asked.
        detection = self._clarifier.detect(question) if self._clarifier else None
        if self._planner is not None:
            route_reason = ""
            if multi is None:
                router = self._router or RuleRouter()
                # Classify under its own qid. A real model gets a stable
                # trace id; a scripted model needs a *separate* turn key
                # so the classification reply cannot consume the turn
                # the answer loop will later ask for under `qid`.
                multi = router.is_multi_step(
                    question, qid=f"{qid}.route" if qid else None
                )
                route_reason = getattr(router, "last_reason", "")
            if multi:
                return self.run_plan(
                    question,
                    qid=qid,
                    session_id=session_id,
                    budget=budget or self._budget,
                    clock=clock,
                    detection=detection,
                    route_reason=route_reason,
                )
        session_id = session_id or uuid.uuid4().hex[:8]
        self._active_session_id = session_id
        session = self._store.create(session_id, clock=clock)
        if self._ledger is not None:
            self._ledger.reset(session_id)
        self._active_qid = qid or ""
        effective = budget or self._budget
        session.append(
            "session_started",
            {
                "question": question,
                "qid": qid,
                "max_turns": effective.max_turns,
                "budget": asdict(effective),
                "assumptions": list(detection.assumptions) if detection else [],
                # A caliber recalled from memory is not an assumption,
                # but its confirmed text may still be quoted in an
                # answer; keeping it in the log lets the grounding
                # allowlist be derived instead of remembered.
                "confirmed_calibers": [
                    [term, fact]
                    for term, fact in (detection.resolved if detection else ())
                ],
            },
        )
        session.append("subject_bound", _subject_payload(self._subjects))
        if self._principal is not None:
            # The identity is stamped before the first model turn. Its
            # timestamp is the preceding event's, so a scripted run and
            # its replay share one clock instead of reading wall time.
            bind_principal(
                session,
                self._principal,
                session_id=session_id,
                at=session.events[-1].ts,
            )
        if self._refusal is not None:
            hit = self._refusal.classify(question)
            if hit is not None:
                # A refused request is a recorded fact, not a silent
                # no-op: the attempt is what a security reader counts.
                session.append(
                    "refusal_recorded",
                    hit.event_payload(
                        surface="question",
                        actor=derive_principal(session.events),
                    ),
                )
                self._transition(session, Lifecycle.running)
                session.append(
                    "session_finished", {"stopped": "refused", "final": hit.render()}
                )
                self._transition(session, Lifecycle.done)
                return self._finish(session.replay(), session_id)
        specs = self._tools.specs()
        # A new session starts with no repair history but with the
        # verified corrections of the same semantic domain. Recall is a
        # gate, not a ranking: domain, verification and age are checked
        # in the store before anything reaches the system prompt.
        recalled = self._repair.start(qid=qid or "") if self._repair else ()
        if recalled:
            session.append(
                "lesson_recalled",
                {
                    "action": "recall_lessons",
                    "domain": self._repair.domain if self._repair else "",
                    "count": len(recalled),
                    "qids": [lesson.qid for lesson in recalled],
                    "error_classes": [lesson.error_class for lesson in recalled],
                },
            )
        # The brief is assembled before the first model turn and folded
        # into the system prompt — the model's first reply already sees
        # the selected context, not the full dump. A question with no
        # builder attached behaves exactly as before: the full catalog
        # arrives only if the model calls get_schema itself.
        token_budget = self._context_token_budget()
        brief = (
            self._builder.build(question, token_budget=token_budget)
            if self._builder
            else None
        )
        system_text = system_prompt(specs, brief, self._system_body)
        if self._gate is not None:
            system_text += "\n\n" + GOVERNANCE_NOTICE
        if self._subjects.bound:
            system_text += (
                f"\n\n当前会话主体：{self._subjects.current.name}。"
                "可见行与列由系统策略在编译期决定，主体身份不接受工具参数覆盖。"
            )
        if recalled:
            lines = "\n".join(f"- {lesson.render()}" for lesson in recalled)
            system_text += (
                "\n\n与当前域相关的已验证教训（判定器或人工复核、未过期）：\n" + lines
            )
        if detection is not None and detection.resolved:
            lines = "\n".join(f"- {term}：{fact}" for term, fact in detection.resolved)
            system_text += (
                "\n\n本会话已确认的口径（来自记忆，不要再问，也不要另选口径）：\n"
                + lines
            )
        if detection is not None and detection.assumptions:
            lines = "\n".join(f"- {note}" for note in detection.assumptions)
            system_text += (
                "\n\n本次按声明的默认口径处理（不向用户提问；结论必须标注该假设）：\n"
                + lines
            )
        system_event = message_payload(Message("system", text=system_text))
        if brief is not None and self._builder is not None:
            # Context assembly is host work with no events of its own.
            # Bracket it with the same span() entry as any other work
            # outside the loop: the selection becomes a fact in the ONE
            # log, not a second observation stream. Only the shape of
            # the selection is written — its text is already in the
            # system event above, and is not copied here.
            with span(
                session,
                "gen_ai.retrieval",
                kind="retrieval",
                attributes=self._builder.trace_facts(brief, token_budget=token_budget),
            ):
                session.append("message_added", system_event)
        else:
            session.append("message_added", system_event)
        session.append("message_added", message_payload(Message("user", text=question)))
        self._transition(session, Lifecycle.running)
        if detection is not None and detection.request is not None:
            return self._need_clarification(session, session_id, detection.request)
        return self._run(session, session_id, specs)

    async def answer_async(
        self,
        question: str,
        *,
        qid: str | None = None,
        session_id: str | None = None,
        budget: Budget | None = None,
        multi: bool | None = None,
        clock: Callable[[], datetime] | None = None,
        subject: Subject | None = None,
    ) -> AgentRun:
        """The async face of answer(): the same synchronous loop, run in
        a worker thread so an event loop can await it beside its
        siblings.

        The loop body stays synchronous on purpose. What an agent waits
        on is model and tool IO, and a blocked worker thread releases
        the event loop just as well as a coroutine would — rewriting the
        proven loop as coroutines would re-test everything the previous
        chapters already checked, to buy nothing the fan-out needs.
        """
        return await asyncio.to_thread(
            self.answer,
            question,
            qid=qid,
            session_id=session_id,
            budget=budget,
            multi=multi,
            clock=clock,
            subject=subject,
        )

    def run_plan(
        self,
        question: str,
        *,
        qid: str | None = None,
        session_id: str | None = None,
        plan: Plan | None = None,
        budget: Budget | None = None,
        max_replans: int = 1,
        replan_mode: str = "local",
        clock: Callable[[], datetime] | None = None,
        detection: Detection | None = None,
        route_reason: str = "",
    ) -> AgentRun:
        """Answer a multi-step question by walking a plan.

        The orchestrator session holds the plan's life — created,
        stepped, replanned, finished — while each step runs as its own
        session with its own share of the budget: a step sees the
        task, the skeleton, and its dependencies' finished answers,
        never their raw tool output. Steps run on fresh agent
        instances because one agent steers one session's lifecycle.
        """
        if self._planner is None:
            raise ValueError("run_plan needs a planner attached to the agent")
        session_id = session_id or uuid.uuid4().hex[:8]
        self._active_session_id = session_id
        session = self._store.create(session_id, clock=clock)
        effective = budget or self._budget
        session.append(
            "session_started",
            {
                "question": question,
                "qid": qid,
                "max_turns": effective.max_turns,
                "budget": asdict(effective),
                "mode": "plan",
                "assumptions": list(detection.assumptions) if detection else [],
                "confirmed_calibers": [
                    [term, fact]
                    for term, fact in (detection.resolved if detection else ())
                ],
            },
        )
        session.append("subject_bound", _subject_payload(self._subjects))
        # The plan lane returns before `answer` writes its user turn, so
        # the orchestrator log would have no question to re-derive on a
        # replay or a follow-up. The transcript is the log, not the live
        # frame stream — write the turn here too.
        session.append("message_added", message_payload(Message("user", text=question)))
        # An orchestrator is not exempt from the entrance gate. Planning
        # sub-steps before the caliber is fixed would compile a guess into
        # several sessions rather than one.
        if detection is not None and detection.request is not None:
            self._transition(session, Lifecycle.running)
            return self._need_clarification(session, session_id, detection.request)
        plan = (
            plan
            if plan is not None
            else self._planner.make_plan(question, qid=f"{qid}.plan" if qid else None)
        )
        violations = validate_plan(plan)
        if violations:
            # A caller-supplied plan meets the same door the model's
            # plans meet: structure the executor can walk, or nothing.
            raise PlanInvalidError("; ".join(violations))
        # Each step is a fresh loop that must read the contract, run a
        # query and answer on its own. A single-answer ceiling split N
        # ways starves every step, so give the task N shares; sub_budget
        # then hands each step one full share back.
        shares = max(1, len(plan.steps))
        effective = replace(
            effective,
            max_turns=effective.max_turns * shares,
            max_tokens=effective.max_tokens * shares,
            max_tool_calls=effective.max_tool_calls * shares,
        )
        session.append(
            "plan_created",
            {
                "question": question,
                "plan": plan.to_dict(),
                "route_reason": route_reason,
                "budget": asdict(effective),
            },
        )
        self._transition(session, Lifecycle.running)
        tokens_in = tokens_out = 0
        step_seq = 0
        # A step answers in its own session, so its ledger must be its
        # own too: sharing one would let a step's reset erase the sheet
        # another step is still citing. Caliber notes from the entrance
        # are inherited explicitly, since a step cannot read its
        # parent's event log.
        step_literals = (list(detection.assumption_literals()) if detection else []) + [
            token
            for _, fact in (detection.resolved if detection else ())
            for token in numeric_literals(fact)
        ]

        def runner(step, prompt: str, sub: Budget) -> StepResult:
            nonlocal step_seq, tokens_in, tokens_out
            step_seq += 1
            step_sid = f"{session_id}.{step.id}.{step_seq:02d}"
            session.append(
                "step_started",
                {"step_id": step.id, "goal": step.goal, "session": step_sid},
            )
            step_agent = Agent(
                self._model,
                self._tools,
                self._store,
                retry_policy=self._retry_policy,
                builder=self._builder,
                compactor=self._compactor,
                subjects=self._subjects,
                system_body=self._system_body,
                ledger=(
                    GroundingLedger(
                        claim_slots_enabled=self._ledger.claim_slots_enabled
                    )
                    if self._ledger is not None
                    else None
                ),
                grounding_enabled=self._grounding_enabled,
                max_restatements=self._max_restatements,
                inherited_literals=step_literals,
            )
            run = step_agent.answer(
                prompt,
                qid=f"{qid}.{step.id}" if qid else step.id,
                session_id=step_sid,
                budget=sub,
                # The orchestrator's clock must reach the step sessions:
                # a step stamped with wall time would make a replayed plan
                # byte-different from the run that produced it.
                clock=clock,
            )
            tokens_in += run.usage.input_tokens
            tokens_out += run.usage.output_tokens
            result = StepResult(
                step.id,
                run.stopped == "answered",
                run.stopped,
                run.final,
                run.usage.input_tokens + run.usage.output_tokens,
            )
            session.append(
                "step_done",
                {
                    "step_id": step.id,
                    "ok": result.ok,
                    "stopped": run.stopped,
                    "answer": run.final,
                    "session": step_sid,
                    "tokens": result.tokens,
                    # The step's sheets live in its own ledger, which the
                    # orchestrator's assembly never sees. Record them on
                    # the fact itself so the service can hand the browser
                    # the same charts a single-loop answer would show.
                    "tables": [
                        sheet.to_dict()  # type: ignore[attr-defined]
                        for sheet in (
                            step_agent._ledger.sheets if step_agent._ledger else ()
                        )
                    ],
                },
            )
            return result

        outcome = execute_plan(
            runner,
            plan,
            question=question,
            budget=effective,
            max_replans=max_replans,
            replan_mode=replan_mode,  # type: ignore[arg-type]
            planner=_QidPlanner(self._planner, qid),
            on_replan=lambda rec: session.append("replanned", rec),
        )
        # A summarising step can stop as answered with no prose (the
        # model spent its turns on tools). Deliver the nearest step that
        # actually said something rather than an empty final answer.
        final = outcome.final or next(
            (result.answer for result in reversed(outcome.steps) if result.answer),
            None,
        )
        session.append(
            "session_finished",
            {"stopped": outcome.stopped, "final": final},
        )
        self._transition(session, Lifecycle.done)
        return AgentRun(
            question,
            [],
            final,
            outcome.stopped,  # type: ignore[arg-type]
            Usage(tokens_in, tokens_out),
            session_id,
        )

    def followup(
        self,
        session_id: str,
        question: str,
        *,
        qid: str | None = None,
        clarified: tuple[str, str] | None = None,
        answer: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> AgentRun:
        """Continue a session with the next user turn.

        A conversation is a session that ends when the user stops
        asking, not when one question is answered — the follow-up is the
        done -> running edge. ``clarified`` is a (term, fact) pair the
        user confirmed in an earlier chapter's shape; it lands as a
        clarified_term event, the pin the compactor will not fold.

        ch23 adds ``answer``: the reply to a pending option-shaped
        question. The request is rebuilt from the event log, resolved to
        exactly one option (or the declared default), and written back
        through the clarifier's three writes. A session stopped at
        needs_clarification cannot be continued without it — otherwise
        the loop would proceed as if the ambiguity had been settled.
        An `ungrounded` stop already delivered its answer with a warning,
        so the conversation may continue from it. Other stop reasons do
        not reopen.
        """
        session = self._store.load(session_id, clock=clock)
        state = session.replay()
        self._active_qid = qid or state.qid or ""
        if state.stopped not in ("answered", "needs_clarification", "ungrounded"):
            raise IllegalTransitionError(
                f"followup needs an answered or clarifying session; "
                f"{session_id!r} is {state.stopped!r}"
            )
        pending = self._clarifier.pending(session.events) if self._clarifier else None
        if pending is not None and answer is None:
            raise IllegalTransitionError(
                "a pending clarification must be resolved with answer=..."
            )
        self._lifecycle = state.lifecycle or Lifecycle.done
        self._transition(session, Lifecycle.running)
        payload = message_payload(Message("user", text=question))
        if qid is not None:
            payload["qid"] = qid
        session.append("message_added", payload)
        if pending is not None:
            try:
                resolution = self._clarifier.resolve(pending, answer)
            except ClarificationError as exc:
                raise IllegalTransitionError(str(exc)) from exc
            self._clarifier.record(
                session, resolution, request=pending, session_id=session_id
            )
        elif clarified is not None:
            term, fact = clarified
            session.append("clarified_term", {"term": term, "fact": fact})
        return self._run(session, session_id, self._tools.specs())

    def _context_token_budget(self) -> int:
        # The context slice is half the run's token ceiling, capped — the
        # brief rides in every turn's request, so it cannot be most of
        # the run budget.
        return max(400, self._budget.max_tokens // 2)

    def resume(self, session_id: str) -> AgentRun:
        session = self._store.load(session_id)
        state = session.replay()
        self._active_qid = state.qid or ""
        # A version-1 log carries no lifecycle trace; assume the running
        # position its events imply instead of inventing a trace.
        self._lifecycle = state.lifecycle or Lifecycle.running
        if state.stopped == "cancelled":
            # Resume is exactly this move; the fold reopens the session.
            self._transition(session, Lifecycle.running)
        elif state.stopped != "running":
            return self._finish(state, session_id)
        return self._run(session, session_id, self._tools.specs())

    def resume_approval(
        self,
        session_id: str,
        *,
        approver: str,
        approve: bool = True,
        now: datetime | None = None,
    ) -> AgentRun:
        """Reopen a suspended session after a person's decision.

        The decision is an event in the same log the ticket came from.
        A grant clears the earlier stop through the lifecycle move, and
        the suspended tool call is re-dispatched by the existing resume
        path — there is no second executor state to restore. A denial
        ends the session with a refusal instead.
        """
        if self._gate is None:
            raise ValueError("resume_approval needs an approval gate")
        session = self._store.load(session_id)
        self._active_session_id = session_id
        state = session.replay()
        self._active_qid = state.qid or ""
        if state.stopped != "needs_approval":
            raise ApprovalError(
                f"session {session_id!r} is {state.stopped}, not needs_approval"
            )
        ticket = last_ticket(session.events)
        self._lifecycle = state.lifecycle or Lifecycle.waiting_approval
        if approve:
            self._gate.grant(session, ticket, approver=approver, now=now)
            self._transition(session, Lifecycle.running)
            return self._run(session, session_id, self._tools.specs())
        self._gate.deny(session, ticket, approver=approver, now=now)
        self._transition(session, Lifecycle.done)
        session.append(
            "session_finished",
            {"stopped": "refused", "final": "审批被拒绝：本次调用不执行"},
        )
        return self._finish(session.replay(), session_id)

    def trace(self, session_id: str) -> SpanTree:
        """The online reader uses the SAME derivation as the offline one.

        The loop keeps no span tree, measures no duration, and opens no
        second sink. Asking an agent for a trace loads that session's
        log and folds it — the identical function a reader runs months
        later on the JSONL file. That is why online == offline holds by
        construction rather than by a test that could rot.
        """
        return derive_spans(
            self._store.load(session_id).events,
            session_id=session_id,
            redaction=self._redaction,
        )

    def _run(self, session: Session, session_id: str, specs) -> AgentRun:
        try:
            state, pending_request, governance_signal = self._repair_dangling(session)
            if pending_request is not None:
                # A crashed run can be resumed into a compiler refusal
                # that asks about two join paths. The replay must not
                # swallow it and continue with an unchosen path.
                return self._need_clarification(session, session_id, pending_request)
            if isinstance(governance_signal, ApprovalTicket):
                return self._wait_approval(session, session_id, governance_signal)
            if isinstance(governance_signal, GovernanceStop):
                return self._governance_stop(session, session_id, governance_signal)
            if self._lifecycle is Lifecycle.waiting_tool:
                self._transition(session, Lifecycle.running)
            # The log's budget governs a resumed session; the agent's
            # own budget only seeds a fresh one.
            budget = state.budget or self._budget
            meter = BudgetMeter(
                budget,
                turns=state.turns_used,
                tokens=state.tokens_total,
                tool_calls=state.tool_calls_used,
                warned=tuple(state.warned),
            )
            truncated_turns = 0
            while state.stopped == "running":
                exceeded = meter.exceeded()
                if exceeded is not None:
                    return self._budget_stop(session, session_id, exceeded)
                if meter.turns >= budget.max_turns:
                    session.append(
                        "session_finished", {"stopped": "max_turns", "final": None}
                    )
                    self._transition(session, Lifecycle.done)
                    state = session.replay()
                    break
                for dim in meter.take_warnings():
                    session.append("budget_warning", dim.payload())
                if self._cancel_requested:
                    return self._cancelled(session, session_id)
                # The window is checked before the ask, not after the
                # reply: a request that cannot fit is a failure the loop
                # causes, not one it observes.
                state = self._maybe_compact(session, state, meter, session_id)
                reply = self._ask(
                    state,
                    specs,
                    max_tokens=turn_output_cap(
                        budget, budget.max_tokens - meter.tokens
                    ),
                )
                request_chars = len(
                    json.dumps(to_wire(state.messages), ensure_ascii=False)
                )
                meter.account_turn(
                    usage=reply.usage,
                    request_chars=request_chars,
                    reply_chars=len(reply.text or ""),
                )
                in_est = (
                    reply.usage.input_tokens
                    if reply.usage is not None
                    else request_chars // CHARS_PER_TOKEN
                )
                out_est = (
                    reply.usage.output_tokens
                    if reply.usage is not None
                    else len(reply.text or "") // CHARS_PER_TOKEN
                )
                session.append(
                    "budget_updated",
                    {
                        "input_tokens": in_est,
                        "output_tokens": out_est,
                        "tokens_total": meter.tokens,
                        "tool_calls": meter.tool_calls,
                        "turns": meter.turns,
                    },
                )
                if reply.text:
                    session.append(
                        "message_added",
                        message_payload(Message("assistant", text=reply.text)),
                    )
                if reply.stop_reason == "max_tokens" and not reply.tool_uses:
                    truncated_turns += 1
                    session.append(
                        "message_added",
                        message_payload(Message("user", text=TRUNCATION_HINT)),
                    )
                    if truncated_turns > MAX_TRUNCATION_RETRIES:
                        session.append(
                            "session_finished",
                            {"stopped": "error", "final": reply.text or None},
                        )
                        self._transition(session, Lifecycle.done)
                        return self._finish(session.replay(), session_id)
                    state = session.replay()
                    continue
                if not reply.tool_uses:
                    finished = self._finalize(session, session_id, reply.text or "")
                    if finished is not None:
                        return finished
                    # A failed grounding check is a restatement request,
                    # not an ending. The loop continues with the injected
                    # user message and the same budget meter.
                    state = session.replay()
                    continue
                # Tokens are spent; if the budget is gone, stop before
                # the tools spend anything more.
                exceeded = meter.exceeded()
                if exceeded is not None:
                    return self._budget_stop(session, session_id, exceeded)
                self._transition(session, Lifecycle.waiting_tool)
                calls = [
                    ToolCall(id=u.id, name=u.name, args=u.args) for u in reply.tool_uses
                ]
                for call in calls:
                    session.append(
                        "tool_called",
                        {"id": call.id, "name": call.name, "args": call.args},
                    )
                    meter.account_tool_call()
                for i, call in enumerate(calls):
                    exceeded = meter.exceeded()
                    if exceeded is not None:
                        # Close the pairs that never started — the same
                        # rule a cancel follows, on the same boundary.
                        for rest in calls[i:]:
                            self._append_result(
                                session,
                                ToolResult(
                                    rest.id, False, "not dispatched: budget exceeded"
                                ),
                            )
                        return self._budget_stop(session, session_id, exceeded)
                    try:
                        signal = self._dispatch_one(session, call)
                    except KeyboardInterrupt:
                        # Close the pairs that never started, so the log
                        # holds no dangling call after a cooperative cancel.
                        for rest in calls[i + 1 :]:
                            self._append_result(
                                session,
                                ToolResult(rest.id, False, "not dispatched: cancelled"),
                            )
                        raise
                    if isinstance(signal, ApprovalTicket):
                        # A sensitive call waits for a person. The call
                        # stays in the log with no result, which is the
                        # same shape ch05 uses for a crashed run and the
                        # exact shape resume() re-dispatches.
                        for rest in calls[i + 1 :]:
                            self._append_result(
                                session,
                                ToolResult(
                                    rest.id, False, "not dispatched: approval pending"
                                ),
                            )
                        return self._wait_approval(session, session_id, signal)
                    if isinstance(signal, GovernanceStop):
                        for rest in calls[i + 1 :]:
                            self._append_result(
                                session,
                                ToolResult(
                                    rest.id, False, "not dispatched: governance stop"
                                ),
                            )
                        return self._governance_stop(session, session_id, signal)
                    if isinstance(signal, ClarificationRequest):
                        # The compiler found two equally short paths. No
                        # rewrite can choose between them, so the session
                        # stops at the same boundary an escalation uses.
                        for rest in calls[i + 1 :]:
                            self._append_result(
                                session,
                                ToolResult(
                                    rest.id, False, "not dispatched: clarification"
                                ),
                            )
                        return self._need_clarification(session, session_id, signal)
                    if signal is not None:
                        # Escalation is a hard stop at the same event
                        # boundary a cancel uses: the pairs that never
                        # started are closed, then the session ends with
                        # the handoff as its final text.
                        for rest in calls[i + 1 :]:
                            self._append_result(
                                session,
                                ToolResult(rest.id, False, "not dispatched: escalated"),
                            )
                        return self._escalated(session, session_id, signal)
                self._transition(session, Lifecycle.running)
                if self._cancel_requested:
                    return self._cancelled(session, session_id)
                state = session.replay()
            return self._finish(session.replay(), session_id)
        except KeyboardInterrupt:
            return self._cancelled(session, session_id)
        except FatalError as exc:
            return self._failed(session, session_id, exc)

    def _maybe_compact(
        self,
        session: Session,
        state: AgentState,
        meter: BudgetMeter,
        session_id: str,
    ) -> AgentState:
        """One check per loop pass, before the ask. The compacted event
        is the fact; replay re-derives the working set from it, and a
        failed summary falls back to the uncompact state — the session
        keeps its memory and its budget keeps the bill."""
        if self._compactor is None:
            return state
        if not self._compactor.check(session.events, state.messages):
            return state
        result = self._compactor.compact(
            state.messages, pinned=state.pinned, session_id=session_id
        )
        if result.failed or result.folded_turns:
            session.append("compacted", compaction_payload(result))
            meter.account_compaction(usage=result.usage)
            return session.replay()
        return state

    def _budget_stop(
        self, session: Session, session_id: str, exceeded: DimensionUsage
    ) -> AgentRun:
        """A designed stop: the budget did its job. The event order is
        the fact, the lifecycle move, then the finish — the same order
        every other stop writes."""
        session.append("budget_exceeded", exceeded.payload())
        self._transition(session, Lifecycle.done)
        session.append(
            "session_finished",
            {"stopped": "budget_exceeded", "final": None, "budget": exceeded.payload()},
        )
        return self._finish(session.replay(), session_id)

    def _escalated(
        self, session: Session, session_id: str, handoff: Handoff
    ) -> AgentRun:
        """A designed stop with a deliverable. The handoff is written as
        its own event and becomes the session's final text: whoever picks
        it up reads the error history and the strategies already tried."""
        session.append("repair_escalated", handoff.event_payload())
        self._transition(session, Lifecycle.done)
        session.append(
            "session_finished",
            {"stopped": "escalated", "final": handoff.render()},
        )
        return self._finish(session.replay(), session_id)

    def _need_clarification(
        self,
        session: Session,
        session_id: str,
        request: ClarificationRequest,
    ) -> AgentRun:
        """A designed stop with a question as its deliverable. The loop
        does not consume a model turn to produce it, and the repair loop
        never sees a `rejected` result: rewriting cannot settle a caliber
        or choose between two equally short paths. The user's answer
        arrives through followup(), which resolves and records it."""
        text = request.render()
        session.append("clarification_requested", request.event_payload())
        session.append(
            "message_added", message_payload(Message("assistant", text=text))
        )
        self._transition(session, Lifecycle.done)
        session.append(
            "session_finished",
            {"stopped": "needs_clarification", "final": text},
        )
        return self._finish(session.replay(), session_id)

    def _export_answer(self, session: Session, text: str | None) -> str | None:
        """The answer exit. The same rule set is used by trace and audit.

        Without a redaction assembly this is the identity function, so
        the earlier chapters' final texts are unchanged. With one, the
        event carries only the rule names and the hit count: the log
        keeps the original text for replay, and the deliverable is the
        masked form.
        """
        if text is None or self._redaction is None:
            return text
        out = self._redaction.answer(text)
        session.append(
            "redaction_applied",
            self._redaction.event_payload(
                "answer", out, actor=derive_principal(session.events)
            ),
        )
        return out.text

    def _wait_approval(
        self, session: Session, session_id: str, ticket: ApprovalTicket
    ) -> AgentRun:
        """A designed stop that a person can reopen.

        The ticket event is already in the log; the lifecycle move is
        what replay uses to clear this stop when the grant arrives. No
        tool result is written for the suspended call, so resume() finds
        exactly one dangling call to re-dispatch.
        """
        assert any(
            event.kind == "approval_requested"
            and event.payload.get("ticket_id") == ticket.ticket_id
            for event in session.events
        ), "a suspended call must have its ticket in the log"
        if self._lifecycle is not Lifecycle.waiting_approval:
            self._transition(session, Lifecycle.waiting_approval)
        session.append("session_finished", {"stopped": "needs_approval", "final": None})
        return self._finish(session.replay(), session_id)

    def _governance_stop(
        self, session: Session, session_id: str, signal: GovernanceStop
    ) -> AgentRun:
        """A refusal is an ending with a reason as its deliverable."""
        final = self._export_answer(session, signal.final)
        self._transition(session, Lifecycle.done)
        session.append("session_finished", {"stopped": signal.stopped, "final": final})
        return self._finish(session.replay(), session_id)

    def _assumption_literals(self, events: Sequence[Event]) -> tuple[str, ...]:
        """Caliber notes are the only numbers allowed in an answer that
        did not come from a result cell. Deriving them from the event log
        keeps a resumed session's allowlist identical to the original
        one — no second copy of the session's state is kept in memory."""
        literals: list[str] = list(self._inherited_literals)
        for event in events:
            if event.kind == "session_started":
                for note in event.payload.get("assumptions") or []:
                    literals.extend(numeric_literals(str(note)))
                for pair in event.payload.get("confirmed_calibers") or []:
                    literals.extend(numeric_literals(str(pair[-1])))
            elif event.kind == "clarification_resolved":
                # A confirmed window ("近 7 天") and a defaulted one are
                # both declared caliber text that an answer may quote;
                # neither is a number the result set has to supply.
                literals.extend(numeric_literals(str(event.payload.get("note", ""))))
        return tuple(literals)

    def _finalize(
        self, session: Session, session_id: str, text: str
    ) -> AgentRun | None:
        """The answer boundary. Without a ledger — or with the gate
        switched off at deployment — the loop behaves exactly as it did
        in ch22 (the earlier chapters' assemblies do not arm this gate).
        With one, every number in the prose must resolve to a claim slot
        or a declared assumption — but only when the session actually
        produced result cells: a schema-exploration turn has no cells to
        ground, so its numbers pass ungated under a grounding_skipped
        note. A failure is a restatement request; a repeated failure
        still delivers the answer, prefixed with its unsourced numbers,
        and stops as `ungrounded`."""
        if self._ledger is None or not self._grounding_enabled:
            # The verifier is off, but the model may still have echoed a
            # slot from an earlier turn or a step hand-off. Fill the ones
            # we know and drop the rest: no literal {cN} may reach the
            # user just because the gate was disabled.
            claims = self._ledger.claims if self._ledger is not None else ()
            final = self._export_answer(
                session, render_slots_for_delivery(text, claims)
            )
            session.append("session_finished", {"stopped": "answered", "final": final})
            self._transition(session, Lifecycle.done)
            return self._finish(session.replay(), session_id)

        verification = self._ledger.verify(
            text, allowed_literals=self._assumption_literals(session.events)
        )
        payload = verification.event_payload()
        payload["result_hashes"] = [sheet.result_hash for sheet in self._ledger.sheets]
        if not self._ledger.claims:
            # The gate's premise is that answer numbers come from result
            # cells. With no cells there is nothing to verify against:
            # the numbers legitimately came from the schema face (or the
            # user's own words), and forcing a restatement against an
            # empty slot list can only strip them. The event still says
            # the check did not run, so an audit sees the difference
            # between "passed" and "not applicable".
            session.append(
                "grounding_skipped",
                {
                    "reason": "no_claims",
                    "message": "本回合无结果集，数字未做溯源校验",
                    "unsourced": payload["unsourced"],
                },
            )
            final = self._export_answer(session, text)
            session.append("session_finished", {"stopped": "answered", "final": final})
            self._transition(session, Lifecycle.done)
            return self._finish(session.replay(), session_id)
        if verification.ok:
            session.append("grounding_checked", payload)
            # The assistant message in the log keeps the model's own
            # slot references; `final` is the deliverable with the slots
            # filled from the sheet. Both are auditable against the same
            # claims.
            session.append(
                "session_finished",
                {
                    "stopped": "answered",
                    "final": self._export_answer(session, verification.rendered),
                },
            )
            self._transition(session, Lifecycle.done)
            return self._finish(session.replay(), session_id)

        session.append("grounding_failed", payload)
        failures = sum(
            1 for event in session.events if event.kind == "grounding_failed"
        )
        if failures > self._max_restatements:
            # A restatement that keeps failing may be a false positive;
            # the cost of that must be a warning on the deliverable, not
            # the whole session's work thrown away. The stop reason stays
            # `ungrounded` so audits and metrics still see the failure.
            final = self._export_answer(session, verification.render_delivered())
            session.append(
                "session_finished", {"stopped": "ungrounded", "final": final}
            )
            self._transition(session, Lifecycle.done)
            return self._finish(session.replay(), session_id)
        hint = verification.render() + "\n" + self._ledger.claim_text()
        session.append("message_added", message_payload(Message("user", text=hint)))
        return None

    def _ask(self, state: AgentState, specs, *, max_tokens: int | None = None) -> Reply:
        try:
            return call_with_retry(
                lambda: self._model.ask_turn(
                    state.messages, specs, qid=state.qid, max_tokens=max_tokens
                ),
                policy=self._retry_policy,
            )
        except Exception as exc:
            # Transport that stays down (or a non-retryable failure) has
            # no observation channel at the model face — the protocol
            # needs whole turns — so the honest outcome is a clean stop.
            raise FatalError(f"model call failed after retries: {exc}") from exc

    def _dispatch_one(
        self, session: Session, call: ToolCall
    ) -> Handoff | ClarificationRequest | ApprovalTicket | GovernanceStop | None:
        """Invoke one call and append its result event under policy.

        The registry reports its own failures (bad args, timeouts,
        execution errors) as results — those never reach this try. What
        still raises here is the pipeline itself breaking, classified as
        before. A classified tool failure also enters the repair loop.

        Governance adds two signals that are not tool results: a pending
        ticket suspends the session at the same event boundary, and a
        GovernanceStop ends it. Neither is reported to the repair loop,
        because a rewrite hint for a refused request is a bypass.
        """
        if self._refusal is not None:
            rendered = json.dumps(
                call.args, ensure_ascii=False, sort_keys=True, default=str
            )
            hit = self._refusal.classify(rendered)
            if hit is not None:
                session.append(
                    "refusal_recorded",
                    hit.event_payload(
                        surface="tool_call",
                        tool=call.name,
                        actor=derive_principal(session.events),
                    ),
                )
                error = ToolError("rejected", hit.reason, hit.hint)
                session.append(
                    "tool_result",
                    {
                        "id": call.id,
                        "ok": False,
                        "output": hit.render(),
                        "error": asdict(error),
                    },
                )
                return GovernanceStop("refused", hit.render())
        if self._gate is not None:
            decision = self._gate.authorize(call, events=session.events)
            if decision.state == "deny":
                if decision.reason == "expired" and decision.ticket is not None:
                    ticket = decision.ticket
                    if derive_approvals(session.events).get(ticket.ticket_id) == (
                        "pending"
                    ):
                        self._gate.expire(session, ticket)
                return GovernanceStop(
                    "refused", f"审批未通过（{decision.reason}）：本次调用不执行"
                )
            if decision.state == "pending":
                return self._gate.request(
                    session,
                    call,
                    principal=self._principal,
                    session_id=self._active_session_id,
                )
            self._tools.grant(self._gate.grant_for(call, decision))
        try:
            result = self._tools.invoke(call)
        except ApprovalRequired:
            # The execution boundary refused even though the loop handed
            # over a permit — a mismatched fingerprint or a direct invoke.
            # Suspending is the honest outcome; the tool body never ran.
            if self._gate is None:
                raise
            return self._gate.request(
                session,
                call,
                principal=self._principal,
                session_id=self._active_session_id,
            )
        except KeyboardInterrupt:
            # Close the pair even though the tool never ran — an unclosed
            # call/result pair is the one shape that muddies the log.
            self._append_result(
                session,
                ToolResult(call.id, False, "dispatch interrupted by cancellation"),
            )
            raise
        except Exception as exc:
            if not issubclass(classify_exception(exc), ObservableError):
                # Fatal (or retryable at the tool face: the tool's
                # dependencies are gone) — feeding this to the model as
                # information is how a dead database burns the budget.
                raise FatalError(f"tool dependency failed: {exc}") from exc
            result = ToolResult(call.id, False, f"tool error: {exc}")
        return self._append_result(
            session,
            result,
            qid=self._active_qid,
            sql=str(call.args.get("sql", "")),
        )

    def _append_result(
        self,
        session: Session,
        result: ToolResult,
        *,
        qid: str = "",
        sql: str = "",
    ) -> Handoff | ClarificationRequest | None:
        session.append(
            "tool_result",
            {
                "id": result.id,
                "ok": result.ok,
                "output": result.output,
                "error": asdict(result.error) if result.error else None,
            },
        )
        # A dry-plan refusal is a decision with a rule attached, not an
        # execution error. Writing the whole report as its own event is
        # what lets trace() attribute a stop to comparability/... or
        # table_allowlist/... without parsing the model-facing text.
        details = result.error.details if result.error else None
        if details and details.get("event") == "dry_plan_failed":
            session.append("dry_plan_failed", dict(details["payload"]))
        if details and details.get("event") == "semantic_sql_rejected":
            # The SQL lane's refusal is a decision with a gate attached.
            # Keeping it in the same append-only log as the intent lane's
            # refusals lets trace() attribute it without reading prose.
            session.append("semantic_sql_rejected", dict(details["payload"]))
        if details and details.get("event") == "policy_denied":
            payload = dict(details["payload"])
            session.append("policy_denied", payload)
            # A policy refusal is not a repairable error. ch21's loop
            # would map a "rejected" result to `semantic` and inject a
            # rewrite hint, which is precisely the bypass this chapter
            # removes. The refusal goes back as an ordinary user message
            # with the rule and the appeal path, and the loop continues
            # so the user can be told or can change the question.
            denials = payload.get("denials") or []
            lines = ["权限拒绝（把原因与可申请路径转述给用户，不要改写语句绕过）："]
            for denial in denials:
                lines.append(
                    f"  {denial['kind']}/{denial['name']}：{denial['reason']}"
                    f"（可申请路径：{denial['appeal']}）"
                )
            lines.append(SUBJECT_HINT)
            session.append(
                "message_added",
                message_payload(Message("user", text="\n".join(lines))),
            )
            return None
        if details and details.get("event") == "clarification_required":
            # The request is written by _need_clarification, once, at the
            # stop boundary. Keeping one writer means an entered question
            # and a compiler-raised question produce the same event shape.
            return ClarificationRequest.from_dict(dict(details["payload"]))
        if self._repair is None:
            return None
        failure = Failure.from_result(result, qid=qid, sql=sql)
        if failure is None:
            return None
        decision = self._repair.observe(failure)
        session.append("repair_attempt", decision.event_payload())
        if decision.handoff is not None:
            return decision.handoff
        if decision.accepted and decision.hint:
            # The instruction rides as an ordinary user message: the wire
            # speaks the same protocol a real endpoint would see, and the
            # log keeps the structured decision beside it.
            session.append(
                "message_added", message_payload(Message("user", text=decision.hint))
            )
        return None

    def _repair_dangling(
        self, session: Session
    ) -> tuple[
        AgentState,
        ClarificationRequest | None,
        ApprovalTicket | GovernanceStop | None,
    ]:
        state = session.replay()
        pending: ClarificationRequest | None = None
        governance: ApprovalTicket | GovernanceStop | None = None
        # A hard crash can land between a call and its result. Trailing
        # calls without results are re-dispatched — safe only because the
        # tools are read-only: the log cannot say whether a side effect
        # already happened. A re-dispatched call may itself be the one
        # that surfaces an ambiguous join path or an approval that has
        # not been granted.
        while (
            state.messages
            and state.messages[-1].kind == "tool_call"
            and pending is None
            and governance is None
        ):
            call = state.messages[-1].tool_call
            assert call is not None
            signal = self._dispatch_one(session, call)
            if isinstance(signal, ClarificationRequest):
                pending = signal
            elif isinstance(signal, (ApprovalTicket, GovernanceStop)):
                governance = signal
            state = session.replay()
        return state, pending, governance

    def _transition(self, session: Session, to: Lifecycle) -> None:
        if to not in TRANSITIONS[self._lifecycle]:
            raise IllegalTransitionError(
                f"{self._lifecycle.value} -> {to.value} is not a legal transition"
            )
        session.append(
            "lifecycle_changed",
            {"from": self._lifecycle.value, "to": to.value},
        )
        self._lifecycle = to

    def _cancelled(self, session: Session, session_id: str) -> AgentRun:
        if self._lifecycle in _TERMINAL:
            # An interrupt that loses the race to a finished session
            # changes nothing about the outcome.
            return self._finish(session.replay(), session_id)
        self._transition(session, Lifecycle.cancelled)
        session.append("session_finished", {"stopped": "cancelled", "final": None})
        return self._finish(session.replay(), session_id)

    def _failed(self, session: Session, session_id: str, exc: FatalError) -> AgentRun:
        if self._lifecycle in _TERMINAL:
            return self._finish(session.replay(), session_id)
        self._transition(session, Lifecycle.error)
        cause = exc.__cause__ or exc
        session.append(
            "session_finished",
            {
                "stopped": "error",
                "final": None,
                "error": {"type": type(cause).__name__, "message": str(exc)},
            },
        )
        return self._finish(session.replay(), session_id)

    def _finish(self, state: AgentState, session_id: str) -> AgentRun:
        assert state.stopped != "running"
        assert state.question is not None and state.max_turns is not None
        return AgentRun(
            state.question,
            state.messages,
            state.final,
            state.stopped,
            state.usage,
            session_id,
        )
