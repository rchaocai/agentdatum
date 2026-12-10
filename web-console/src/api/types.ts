// The wire contract with the agentdatum service: typed frames over SSE.
// These shapes mirror agentdatum/server.py; a field renamed on
// one side is a compile error here only if the type is updated — which
// is the point of keeping the contract in one file.

export interface RouteInfo {
  task_class: string;
  tier: "weak" | "strong";
  rule: string;
}

export interface EventFrame {
  type: "event";
  seq: number;
  kind: string;
  ts: string;
  payload: Record<string, unknown>;
}

export interface ResultTable {
  sql: string;
  columns: string[];
  rows: string[][];
  truncated: boolean;
  result_hash: string;
}

export interface ResultFrame {
  type: "result";
  replayed: boolean;
  session_id: string;
  stopped: string;
  final: string | null;
  question: string;
  usage: { input_tokens: number; output_tokens: number };
  route: RouteInfo;
  tables: ResultTable[];
}

export interface ApprovalTicket {
  ticket_id: string;
  action: string;
  rule: string;
  tool: string;
  subject: string;
  actor: string;
  reason: string;
  requested_at: string;
  expires_at: string;
  approvers: string[];
}

export type Frame =
  | { type: "begin"; session_id: string; profile: string; route: RouteInfo; idempotent?: boolean }
  | EventFrame
  | ResultFrame
  | { type: "approval"; ticket: ApprovalTicket }
  | { type: "clarification"; options: { label: string; value: string }[] }
  | { type: "end"; stopped: string | null }
  | { type: "error"; kind: string; message: string };

export interface BudgetPreset {
  max_turns: number;
  max_tokens: number;
  max_tool_calls: number;
  wall_clock_s: number;
}

// context names come from the deployment's own budget presets
// (meta.contexts keys); the backend treats unknown names as no-ops,
// so the type is a plain string, not a fixed union.
export interface AskBody {
  question: string;
  profile: string;
  tier?: "weak" | "strong" | "auto";
  session_id?: string;
  answer?: string;
  qid?: string;
  context?: string;
  plan?: "auto" | "plan" | "single";
}

export interface SkillInfo {
  name: string;
  description: string;
  when_to_use: string;
  mode: string;
  references?: string[];
  body?: string;
}

export interface MetaInfo {
  profiles: string[];
  metrics: string[];
  models: string[];
  skills?: SkillInfo[];
  subjects: string[];
  tiers: { weak: string; strong: string };
  contexts?: Record<string, BudgetPreset>;
  default_context?: string;
  plans?: string[];
  plan_enabled?: boolean;
}
