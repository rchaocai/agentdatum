// The chat transcript model: SSE frames reduced to ordered blocks.
// The same reducer derives a transcript from a live /ask stream and
// from a GET /sessions/{id}/events replay — one derivation, two doors,
// the same discipline the service side keeps for its frames.
import type { ApprovalTicket, EventFrame, ResultTable } from "@/api/types";

export interface UserBlock {
  id: string; // user-<seq>, stable across live and replay
  kind: "user";
  text: string;
  ts: string;
}

export interface ToolBlock {
  id: string; // tool-<tool_called payload.id>
  kind: "tool";
  call: string;
  name: string;
  args: unknown;
  status: "running" | "ok" | "error";
  error: { kind?: string; message?: string } | null;
  output: unknown;
}

export interface TurnBlock {
  id: string; // turn-<seq of the user message that started it>
  kind: "turn";
  phase: "thinking" | "done" | "stopped";
  statusText: string;
  budget: string;
  route: { task_class: string; tier: string; rule: string } | null;
  tools: ToolBlock[];
  // The raw log stays one toggle away: the pane is a progress surface,
  // not the audit record — the JSONL file is.
  rawEvents: EventFrame[];
}

export interface FinalBlock {
  id: string;
  kind: "final";
  text: string;
  typed: boolean; // true when replayed or already animated — never re-types
  stopped: string;
  tables: ResultTable[];
  usage: { input_tokens: number; output_tokens: number } | null;
}

export interface PlanStep {
  id: string;
  goal: string;
  depends_on: string[];
  tool_hint: string;
  status: "pending" | "running" | "done" | "error";
  answer: string | null;
  session: string | null;
}

export interface PlanRevision {
  failed_step: string;
  rewritten: string[];
  version: number;
}

export interface PlanBlock {
  id: string;
  kind: "plan";
  question: string;
  version: number;
  steps: PlanStep[];
  revisions: PlanRevision[];
  route_reason?: string;
}

export interface ApprovalBlock {
  id: string; // approval-<ticket_id>
  kind: "approval";
  ticket: ApprovalTicket;
  state: "pending" | "granted" | "denied" | "expired";
}

export interface ClarifyBlock {
  id: string; // clarify-<seq>
  kind: "clarify";
  options: { label: string; value: string }[];
}

export interface NoteBlock {
  id: string;
  kind: "note";
  level: "info" | "warn" | "bad";
  text: string;
}

export type Block =
  | UserBlock
  | TurnBlock
  | FinalBlock
  | PlanBlock
  | ApprovalBlock
  | ClarifyBlock
  | NoteBlock;

export type Blocks = Block[];
