// Frames → blocks, pure. No store, no server: the live /ask stream,
// the /approve stream and the GET /sessions/{id}/events replay all
// reduce through this one function, which is what makes the replayed
// transcript and the live one the same derivation, not two renderers
// that happen to agree.
//
// Turn identity comes from user messages, not from `begin` frames: the
// replay endpoint emits event frames only, and every run — first
// answer, follow-up, resumed approval — starts by appending exactly one
// user message to the log.

import type { ApprovalTicket, EventFrame, Frame } from "@/api/types";
import type {
  Block,
  Blocks,
  FinalBlock,
  PlanBlock,
  PlanRevision,
  PlanStep,
  TurnBlock,
} from "./types";

export const RAW_EVENT_CAP = 200;

const LIFECYCLE_LABELS: Record<string, string> = {
  idle: "就绪",
  running: "运行中",
  waiting_tool: "调用工具",
  waiting_approval: "等待审批",
  done: "结束",
  error: "出错",
  cancelled: "已取消",
};

const NOTE_EVENTS: Record<string, "info" | "warn" | "bad"> = {
  policy_denied: "warn",
  semantic_sql_rejected: "warn",
  dry_plan_failed: "warn",
  grounding_failed: "warn",
  grounding_skipped: "info",
  refusal_recorded: "warn",
  repair_attempt: "info",
  repair_escalated: "bad",
  budget_exceeded: "bad",
};

function lifecycleLabel(to: unknown): string {
  return LIFECYCLE_LABELS[String(to)] ?? String(to ?? "");
}

function budgetText(p: Record<string, unknown>): string {
  const tokens = Number(p.tokens_total ?? 0);
  const calls = Number(p.tool_calls ?? 0);
  const scaled = tokens >= 1_000_000 ? `${(tokens / 1_000_000).toFixed(1)}M` : tokens >= 1000 ? `${(tokens / 1000).toFixed(1)}k` : String(tokens);
  return `${scaled} tokens · ${calls} 次调用`;
}

function noteText(kind: string, p: Record<string, unknown>): string {
  const error = p.error as { message?: string; kind?: string } | undefined;
  const text = p.message ?? error?.message ?? p.reason ?? error?.kind ?? kind;
  return String(text);
}

function payloadOf(frame: EventFrame): Record<string, unknown> {
  return (frame.payload ?? {}) as Record<string, unknown>;
}

function lastTurnIndex(blocks: Blocks): number {
  for (let i = blocks.length - 1; i >= 0; i -= 1) {
    if (blocks[i]!.kind === "turn") return i;
  }
  return -1;
}

function mapLastTurn(blocks: Blocks, update: (turn: TurnBlock) => TurnBlock): Blocks {
  const at = lastTurnIndex(blocks);
  if (at < 0) return blocks;
  const copy = blocks.slice();
  copy[at] = update(copy[at] as TurnBlock);
  return copy;
}

function withRawEvent(turn: TurnBlock, frame: EventFrame): TurnBlock {
  const rawEvents = turn.rawEvents.length < RAW_EVENT_CAP ? [...turn.rawEvents, frame] : turn.rawEvents;
  return { ...turn, rawEvents };
}

function push(blocks: Blocks, block: Block): Blocks {
  return [...blocks, block];
}

// The final block of the run that owns the last turn — the block
// replaced in place when an approval resumes the run and a second
// result arrives.
function currentFinalIndex(blocks: Blocks): number {
  const turnAt = lastTurnIndex(blocks);
  for (let i = blocks.length - 1; i > turnAt; i -= 1) {
    if (blocks[i]!.kind === "final") return i;
  }
  return -1;
}

function closeOpenTurn(blocks: Blocks, phase: "done" | "stopped"): Blocks {
  return mapLastTurn(blocks, (turn) =>
    turn.phase === "thinking" ? { ...turn, phase } : turn,
  );
}

function forceCloseTools(turn: TurnBlock): TurnBlock {
  // A tool that never answered before the stream ended is reported as
  // such — a spinner that never stops would read as work in progress.
  return {
    ...turn,
    tools: turn.tools.map((tool) =>
      tool.status === "running"
        ? { ...tool, status: "error", error: { kind: "no_tool_result" } }
        : tool,
    ),
  };
}

function startTurn(blocks: Blocks, frame: EventFrame, p: Record<string, unknown>): Blocks {
  const closed = closeOpenTurn(blocks, "stopped");
  const turn: TurnBlock = {
    id: `turn-${frame.seq}`,
    kind: "turn",
    phase: "thinking",
    statusText: "运行中",
    budget: "",
    route: null,
    tools: [],
    rawEvents: [],
  };
  return push(
    push(closed, {
      id: `user-${frame.seq}`,
      kind: "user",
      text: String(p.text ?? ""),
      ts: frame.ts,
    }),
    turn,
  );
}

function finishTurn(blocks: Blocks, p: Record<string, unknown>): Blocks {
  const stopped = String(p.stopped ?? "");
  const closed = closeOpenTurn(blocks, stopped === "answered" ? "done" : "stopped");
  const final: FinalBlock = {
    id: `final-${turnIdOf(blocks)}`,
    kind: "final",
    text: String(p.final ?? ""),
    typed: true, // replayed text never re-types
    stopped,
    tables: [], // tables travel only in the result frame — replay shows the answer, not the sheets
    usage: null,
  };
  const at = currentFinalIndex(closed);
  if (at >= 0) {
    // An approval resumed this run: the run finished twice, and the
    // later finish is the one that carries the answer.
    const copy = closed.slice();
    copy[at] = final;
    return copy;
  }
  return push(closed, final);
}

// A persisted sheet record follows `session_finished` in the event log.
// It fills the final block that event just created, so a follow-up (or a
// session reload) keeps the charts the live result frame used to be the
// only carrier of. A log from before this event simply has no record.
function applyTables(blocks: Blocks, value: unknown): Blocks {
  if (!Array.isArray(value) || value.length === 0) return blocks;
  const at = currentFinalIndex(blocks);
  if (at < 0) return blocks;
  const copy = blocks.slice();
  copy[at] = { ...(copy[at] as FinalBlock), tables: value as FinalBlock["tables"] };
  return copy;
}

function updateLastPlan(blocks: Blocks, update: (plan: PlanBlock) => PlanBlock): Blocks {
  for (let i = blocks.length - 1; i >= 0; i -= 1) {
    if (blocks[i]!.kind === "plan") {
      const copy = blocks.slice();
      copy[i] = update(copy[i] as PlanBlock);
      return copy;
    }
  }
  return blocks;
}

function startPlan(blocks: Blocks, frame: EventFrame, p: Record<string, unknown>): Blocks {
  const raw = (p.plan ?? {}) as { version?: unknown; steps?: unknown };
  const steps: PlanStep[] = Array.isArray(raw.steps)
    ? raw.steps.map((item) => {
        const step = item as Record<string, unknown>;
        return {
          id: String(step.id ?? ""),
          goal: String(step.goal ?? ""),
          depends_on: Array.isArray(step.depends_on)
            ? step.depends_on.map(String)
            : [],
          tool_hint: String(step.tool_hint ?? ""),
          status: "pending",
          answer: null,
          session: null,
        };
      })
    : [];
  return push(blocks, {
    id: `plan-${frame.seq}`,
    kind: "plan",
    question: String(p.question ?? ""),
    version: Number(raw.version ?? 1),
    steps,
    revisions: [],
    route_reason: String(p.route_reason ?? ""),
  });
}

function stepStarted(blocks: Blocks, p: Record<string, unknown>): Blocks {
  const id = String(p.step_id ?? "");
  return updateLastPlan(blocks, (plan) => ({
    ...plan,
    steps: plan.steps.map((step) =>
      step.id === id
        ? { ...step, status: "running", session: String(p.session ?? "") }
        : step,
    ),
  }));
}

function stepDone(blocks: Blocks, p: Record<string, unknown>): Blocks {
  const id = String(p.step_id ?? "");
  return updateLastPlan(blocks, (plan) => ({
    ...plan,
    steps: plan.steps.map((step) =>
      step.id === id
        ? {
            ...step,
            status: p.ok ? "done" : "error",
            answer: p.answer == null ? null : String(p.answer),
          }
        : step,
    ),
  }));
}

function planReplanned(blocks: Blocks, p: Record<string, unknown>): Blocks {
  const revision: PlanRevision = {
    failed_step: String(p.failed_step ?? ""),
    rewritten: Array.isArray(p.rewritten) ? p.rewritten.map(String) : [],
    version: Number(p.version ?? 1),
  };
  return updateLastPlan(blocks, (plan) => ({
    ...plan,
    version: revision.version,
    revisions: [...plan.revisions, revision],
  }));
}

function reduceEvent(blocks: Blocks, frame: EventFrame): Blocks {
  const p = payloadOf(frame);
  const keepRaw = (bs: Blocks): Blocks => mapLastTurn(bs, (turn) => withRawEvent(turn, frame));
  switch (frame.kind) {
    case "message_added": {
      const role = String(p.kind ?? "");
      if (role === "user") return startTurn(blocks, frame, p);
      return keepRaw(blocks);
    }
    case "lifecycle_changed":
      return mapLastTurn(blocks, (turn) => ({ ...turn, statusText: lifecycleLabel(p.to) }));
    case "tool_called":
      return mapLastTurn(blocks, (turn) => ({
        ...turn,
        tools: [
          ...turn.tools,
          {
            id: `tool-${String(p.id ?? frame.seq)}`,
            kind: "tool",
            call: String(p.id ?? frame.seq),
            name: String(p.name ?? ""),
            args: p.args ?? null,
            status: "running",
            error: null,
            output: null,
          },
        ],
      }));
    case "tool_result":
      return mapLastTurn(blocks, (turn) => ({
        ...turn,
        tools: turn.tools.map((tool) =>
          tool.call === String(p.id ?? "")
            ? {
                ...tool,
                status: p.ok ? "ok" : "error",
                output: p.output ?? null,
                error: (p.error as { kind?: string; message?: string } | null) ?? null,
              }
            : tool,
        ),
      }));
    case "budget_updated":
      return mapLastTurn(blocks, (turn) => ({ ...turn, budget: budgetText(p) }));
    case "session_finished":
      return finishTurn(blocks, p);
    case "result_tables":
      return applyTables(blocks, p.tables);
    case "plan_created":
      return startPlan(blocks, frame, p);
    case "step_started":
      return stepStarted(blocks, p);
    case "step_done":
      return stepDone(blocks, p);
    case "replanned":
      return planReplanned(blocks, p);
    case "approval_requested": {
      const id = `approval-${String(p.ticket_id ?? "")}`;
      if (blocks.some((b) => b.kind === "approval" && b.id === id)) return blocks;
      return push(blocks, { id, kind: "approval", ticket: p as unknown as ApprovalTicket, state: "pending" });
    }
    case "approval_granted":
    case "approval_denied":
    case "approval_expired": {
      // The decision is a later event in the same log; the card must
      // retire with it or a replayed session looks forever undecided.
      const id = `approval-${String(p.ticket_id ?? "")}`;
      const state = frame.kind === "approval_granted" ? "granted" : frame.kind === "approval_denied" ? "denied" : "expired";
      return blocks.map((b) =>
        b.kind === "approval" && b.id === id ? { ...b, state } : b,
      );
    }
    case "clarification_requested": {
      const raw = Array.isArray(p.options) ? p.options : [];
      const options = raw.map((o) => ({ label: String((o as { label: unknown }).label), value: String((o as { value: unknown }).value) }));
      const signature = options.map((o) => o.value).join("|");
      const exists = blocks.some(
        (b) => b.kind === "clarify" && b.options.map((o) => o.value).join("|") === signature,
      );
      if (exists) return blocks;
      return push(blocks, { id: `clarify-${frame.seq}`, kind: "clarify", options });
    }
    default: {
      const level = NOTE_EVENTS[frame.kind];
      if (level) return push(keepRaw(blocks), { id: `note-${frame.seq}`, kind: "note", level, text: noteText(frame.kind, p) });
      return keepRaw(blocks);
    }
  }
}

function turnIdOf(blocks: Blocks): string {
  const at = lastTurnIndex(blocks);
  return at >= 0 ? (blocks[at] as TurnBlock).id : "none";
}

function applyResult(blocks: Blocks, frame: Extract<Frame, { type: "result" }>): Blocks {
  const withRoute = mapLastTurn(blocks, (turn) => ({ ...turn, route: frame.route }));
  const closed = mapLastTurn(
    closeOpenTurn(withRoute, frame.stopped === "answered" ? "done" : "stopped"),
    forceCloseTools,
  );
  const final: FinalBlock = {
    id: `final-${turnIdOf(closed)}`,
    kind: "final",
    text: frame.final ?? "",
    typed: frame.replayed,
    stopped: frame.stopped,
    tables: frame.tables,
    usage: frame.usage,
  };
  const at = currentFinalIndex(closed);
  if (at >= 0) {
    // An approval resumed this run: the earlier (empty) final from the
    // suspended stop is replaced in place by the real answer.
    const copy = closed.slice();
    copy[at] = final;
    return copy;
  }
  return push(closed, final);
}

export function reduce(blocks: Blocks, frame: Frame): Blocks {
  switch (frame.type) {
    case "begin":
      // Turn identity comes from user messages; `begin` only proves the
      // stream started. The store resets the transcript on it — see
      // stores/chat.ts.
      return blocks;
    case "event":
      return reduceEvent(blocks, frame);
    case "result":
      return applyResult(blocks, frame);
    case "approval": {
      const id = `approval-${frame.ticket.ticket_id}`;
      if (blocks.some((b) => b.kind === "approval" && b.id === id)) return blocks;
      return push(blocks, { id, kind: "approval", ticket: frame.ticket, state: "pending" });
    }
    case "clarification": {
      const signature = frame.options.map((o) => o.value).join("|");
      const exists = blocks.some(
        (b) => b.kind === "clarify" && b.options.map((o) => o.value).join("|") === signature,
      );
      if (exists) return blocks;
      return push(blocks, { id: `clarify-${blocks.length}`, kind: "clarify", options: frame.options });
    }
    case "end":
      return mapLastTurn(
        closeOpenTurn(blocks, frame.stopped && frame.stopped !== "answered" ? "stopped" : "done"),
        forceCloseTools,
      );
    case "error":
      return push(
        mapLastTurn(closeOpenTurn(blocks, "stopped"), forceCloseTools),
        {
          id: `note-error-${blocks.length}`,
          kind: "note",
          level: "bad",
          text: `${frame.kind}: ${frame.message}`,
        },
      );
  }
}
