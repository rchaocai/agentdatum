import { describe, expect, it } from "vitest";

import type { EventFrame, Frame } from "@/api/types";
import { reduce } from "./reducer";
import type { Blocks, FinalBlock, PlanBlock, TurnBlock } from "./types";

function event(seq: number, kind: string, payload: Record<string, unknown>): EventFrame {
  return { type: "event", seq, kind, ts: "2026-11-22T00:00:00Z", payload };
}

// One scripted run: the events the loop writes for a question with one
// tool call, the same sequence the live stream and the replay endpoint
// both emit.
const RUN_EVENTS: Frame[] = [
  event(1, "session_started", { question: "按支付渠道统计已支付订单数。" }),
  event(2, "subject_bound", {}),
  event(3, "message_added", { kind: "user", text: "按支付渠道统计已支付订单数。" }),
  event(4, "lifecycle_changed", { from: "idle", to: "running" }),
  event(5, "message_added", { kind: "assistant", text: "", tool_call: null, tool_result: null }),
  event(6, "tool_called", { id: "t1", name: "semantic_query", args: { metrics: ["订单数"] } }),
  event(7, "tool_result", { id: "t1", ok: true, output: "10 rows", error: null }),
  event(8, "budget_updated", { input_tokens: 900, output_tokens: 80, tokens_total: 980, tool_calls: 1, turns: 1 }),
  event(9, "message_added", { kind: "assistant", text: "按渠道的订单数如下。" }),
  event(10, "session_finished", { stopped: "answered", final: "按渠道的订单数如下。" }),
];

const RESULT: Frame = {
  type: "result",
  replayed: false,
  session_id: "s1",
  stopped: "answered",
  final: "按渠道的订单数如下。",
  question: "按支付渠道统计已支付订单数。",
  usage: { input_tokens: 900, output_tokens: 80 },
  route: { task_class: "default", tier: "strong", rule: "safe_default" },
  tables: [
    { sql: "SELECT ...", columns: ["渠道", "订单数"], rows: [["alipay", "10"]], truncated: false, result_hash: "h1" },
  ],
};

const BEGIN: Frame = {
  type: "begin",
  session_id: "s1",
  profile: "analyst",
  route: { task_class: "default", tier: "strong", rule: "safe_default" },
};

describe("chat reducer", () => {
  it("derives a transcript from a live ask stream", () => {
    const blocks: Blocks = [BEGIN, ...RUN_EVENTS, RESULT].reduce(reduce, [] as Blocks);

    expect(blocks.map((b) => b.kind)).toEqual(["user", "turn", "final"]);
    const turn = blocks[1] as TurnBlock;
    expect(turn.phase).toBe("done");
    expect(turn.tools).toHaveLength(1);
    expect(turn.tools[0]!.status).toBe("ok");
    expect(turn.budget).toContain("980");
    expect(turn.rawEvents.length).toBeGreaterThan(0);
    const final = blocks[2] as FinalBlock;
    expect(final.tables).toHaveLength(1);
    expect(final.typed).toBe(false);
    expect(final.usage).toEqual({ input_tokens: 900, output_tokens: 80 });
  });

  it("replays the same events and tables into the same transcript (modulo typing)", () => {
    const live = [RUN_EVENTS[0], ...RUN_EVENTS.slice(1), RESULT].reduce(reduce, [] as Blocks);
    const replayed = [
      ...RUN_EVENTS,
      event(11, "result_tables", { tables: RESULT.tables }),
      { type: "end", stopped: "answered" } as Frame,
    ].reduce(reduce, [] as Blocks);

    expect(replayed.map((b) => b.id)).toEqual(live.map((b) => b.id));
    expect(replayed.map((b) => b.kind)).toEqual(live.map((b) => b.kind));
    const replayFinal = replayed.at(-1) as FinalBlock;
    const liveFinal = live.at(-1) as FinalBlock;
    expect(replayFinal.text).toBe(liveFinal.text);
    expect(replayFinal.typed).toBe(true); // replayed text never re-types
    expect(replayFinal.tables).toEqual(liveFinal.tables);
  });

  it("keeps the earlier charts when a follow-up replays the session log", () => {
    const frames: Frame[] = [
      ...RUN_EVENTS,
      event(11, "result_tables", { tables: RESULT.tables }),
      event(12, "message_added", { kind: "user", text: "再按城市拆分。" }),
      event(13, "session_finished", { stopped: "answered", final: "按城市。" }),
    ];
    const blocks = frames.reduce(reduce, [] as Blocks);
    const finals = blocks.filter((b) => b.kind === "final") as FinalBlock[];

    expect(finals).toHaveLength(2);
    expect(finals[0]!.tables).toEqual(RESULT.tables);
    expect(finals[1]!.tables).toEqual([]); // this run has no sheets yet
  });

  it("still renders an older replay log that has no result_tables event", () => {
    const replayed = [...RUN_EVENTS, { type: "end", stopped: "answered" } as Frame].reduce(reduce, [] as Blocks);
    expect((replayed.at(-1) as FinalBlock).tables).toEqual([]);
  });

  it("starts a new turn per user message and closes the previous one", () => {
    const followup: Frame[] = [
      ...RUN_EVENTS,
      RESULT,
      event(11, "message_added", { kind: "user", text: "再按城市拆分。" }),
      event(12, "session_finished", { stopped: "answered", final: "按城市。" }),
    ];
    const blocks = followup.reduce(reduce, [] as Blocks);
    expect(blocks.map((b) => b.kind)).toEqual(["user", "turn", "final", "user", "turn", "final"]);
    expect((blocks[1] as TurnBlock).phase).toBe("done");
    expect((blocks[4] as TurnBlock).phase).toBe("done");
  });

  it("pairs tool results by id, ignores unknown ids, force-closes orphans", () => {
    const frames: Frame[] = [
      event(1, "message_added", { kind: "user", text: "q" }),
      event(2, "tool_called", { id: "known", name: "a", args: {} }),
      event(3, "tool_result", { id: "ghost", ok: true, output: "", error: null }),
      { type: "end", stopped: null } as Frame,
    ];
    const blocks = frames.reduce(reduce, [] as Blocks);
    const tools = (blocks[1] as TurnBlock).tools;
    expect(tools).toHaveLength(1);
    expect(tools[0]!.status).toBe("error");
    expect(tools[0]!.error).toEqual({ kind: "no_tool_result" });
  });

  it("surfaces an approval once, from the frame or from the event", () => {
    const ticket = { ticket_id: "tk1", action: "semantic_sql_query", rule: "r1", tool: "semantic_sql_query", subject: "admin", actor: "dev", reason: "", requested_at: "", expires_at: "", approvers: ["reviewer_li"] };
    const base: Frame[] = [
      event(1, "message_added", { kind: "user", text: "q" }),
      event(2, "approval_requested", ticket as unknown as Record<string, unknown>),
    ];
    const viaEvent = base.reduce(reduce, [] as Blocks);
    const viaBoth = [...base, { type: "approval", ticket: { ...ticket } } as Frame].reduce(reduce, [] as Blocks);
    expect(viaEvent.filter((b) => b.kind === "approval")).toHaveLength(1);
    expect(viaBoth.filter((b) => b.kind === "approval")).toHaveLength(1);

    // The decision event retires the card — a replayed session must
    // not look forever undecided.
    const decided = [...base, event(3, "approval_granted", { ticket_id: "tk1", approver: "reviewer_li" })].reduce(reduce, [] as Blocks);
    expect((decided.find((b) => b.kind === "approval") as { state: string }).state).toBe("granted");
  });

  it("an approval resume replaces the suspended final in place", () => {
    const frames: Frame[] = [
      event(1, "message_added", { kind: "user", text: "q" }),
      event(2, "session_finished", { stopped: "needs_approval", final: "" }),
      event(3, "approval_requested", { ticket_id: "tk1" }),
      event(4, "approval_granted", { ticket_id: "tk1", approver: "reviewer_li" }),
      event(5, "session_finished", { stopped: "answered", final: "恢复后的答案。" }),
      { type: "result", replayed: false, session_id: "s", stopped: "answered", final: "恢复后的答案。", question: "q", usage: { input_tokens: 1, output_tokens: 1 }, route: { task_class: "default", tier: "strong", rule: "safe_default" }, tables: [] },
    ];
    const blocks = frames.reduce(reduce, [] as Blocks);
    expect(blocks.filter((b) => b.kind === "final")).toHaveLength(1);
    expect((blocks.find((b) => b.kind === "final") as FinalBlock).text).toBe("恢复后的答案。");

    // The replay path (no result frame) keeps the later finish too —
    // a resumed session must not replay as still suspended.
    const replayed = frames.slice(0, 5).reduce(reduce, [] as Blocks);
    const final = replayed.find((b) => b.kind === "final") as FinalBlock;
    expect(final.text).toBe("恢复后的答案。");
    expect(final.stopped).toBe("answered");
  });

  it("maps rejection events to notes and error frames to a bad note", () => {
    const frames: Frame[] = [
      event(1, "message_added", { kind: "user", text: "q" }),
      event(2, "policy_denied", { message: "薪资不在可见面" }),
      { type: "error", kind: "http_error", message: "401" } as Frame,
    ];
    const blocks = frames.reduce(reduce, [] as Blocks);
    const notes = blocks.filter((b) => b.kind === "note");
    expect(notes).toHaveLength(2);
    expect(notes[0]).toMatchObject({ level: "warn", text: "薪资不在可见面" });
    expect(notes[1]).toMatchObject({ level: "bad", text: "http_error: 401" });
  });

  it("derives a plan card and follows its steps through a replay", () => {
    const plan = {
      version: 1,
      created_by: "model",
      steps: [
        { id: "s1", goal: "查询各渠道订单数", depends_on: [], tool_hint: "semantic_sql_query" },
        { id: "s2", goal: "对比渠道差异", depends_on: ["s1"], tool_hint: "" },
      ],
    };
    const frames: Frame[] = [
      event(1, "message_added", { kind: "user", text: "分析最近的营销状况" }),
      event(2, "plan_created", { question: "分析最近的营销状况", plan }),
      event(3, "step_started", { step_id: "s1", goal: plan.steps[0]!.goal, session: "p.s1.01" }),
      event(4, "step_done", { step_id: "s1", ok: true, stopped: "answered", answer: "渠道 A 有 10 单。", session: "p.s1.01", tokens: 120 }),
      event(5, "step_started", { step_id: "s2", goal: plan.steps[1]!.goal, session: "p.s2.02" }),
      event(6, "replanned", { failed_step: "s2", observation: "stopped=max_turns", mode: "local", kept: ["s1"], rewritten: ["s3"], version: 2 }),
    ];
    const blocks = frames.reduce(reduce, [] as Blocks);
    const card = blocks.find((b) => b.kind === "plan") as PlanBlock;

    expect(card.steps.map((s) => s.status)).toEqual(["done", "running"]);
    expect(card.steps[0]!.answer).toBe("渠道 A 有 10 单。");
    expect(card.version).toBe(2);
    expect(card.revisions[0]).toMatchObject({ failed_step: "s2", rewritten: ["s3"] });
  });

  it("updates only the newest plan when a follow-up replays two runs", () => {
    const plan = { version: 1, steps: [{ id: "s1", goal: "查询订单数", depends_on: [] }] };
    const frames: Frame[] = [
      event(1, "plan_created", { question: "第一问", plan }),
      event(2, "step_done", { step_id: "s1", ok: true, answer: "10 单" }),
      event(3, "plan_created", { question: "第二问", plan }),
      event(4, "step_done", { step_id: "s1", ok: false, answer: "失败" }),
    ];
    const blocks = frames.reduce(reduce, [] as Blocks);
    const cards = blocks.filter((b) => b.kind === "plan") as PlanBlock[];

    expect(cards).toHaveLength(2);
    expect(cards[0]!.steps[0]!.status).toBe("done");
    expect(cards[1]!.steps[0]!.status).toBe("error");
  });

  it("never throws on unknown event kinds", () => {
    const blocks = [
      event(1, "message_added", { kind: "user", text: "q" }),
      event(2, "some_future_kind", { anything: { nested: true } }),
    ].reduce(reduce, [] as Blocks);
    expect(blocks.map((b) => b.kind)).toEqual(["user", "turn"]);
    expect((blocks[1] as TurnBlock).rawEvents).toHaveLength(1);
  });
});
