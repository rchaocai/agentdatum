/* Shared display mappings and the mechanism-view registry — one
   source of truth for nav labels, document titles, and translated
   enum states. */

export const STOP_LABELS: Record<string, string> = {
  answered: "已回答",
  needs_approval: "等待审批",
  needs_clarification: "需要澄清",
  refused: "已拒绝",
  ungrounded: "未溯源",
  cancelled: "已取消",
  error: "出错",
};

export function stopLabel(code: string | null | undefined): string {
  if (!code) return "未结束";
  return STOP_LABELS[code] ?? code;
}

export const DRY_STATE_LABELS: Record<string, string> = {
  passed: "通过",
  failed: "未通过",
  not_applicable: "不适用",
};

export const MECHANISM_VIEWS = {
  compile: {
    label: "语义编译",
    icon: "branch",
    load: () => import("@/views/CompileView.vue"),
  },
  dry_plan: {
    label: "Dry-Plan 五检",
    icon: "check",
    load: () => import("@/views/DryPlanView.vue"),
  },
  contract: {
    label: "契约与真值",
    icon: "shield",
    load: () => import("@/views/ContractView.vue"),
  },
  trace: {
    label: "Trace 回放",
    icon: "clock",
    load: () => import("@/views/TraceView.vue"),
  },
  skills: {
    label: "技能库",
    icon: "zap",
    load: () => import("@/views/SkillsView.vue"),
  },
} as const;

export type MechanismViewKey = keyof typeof MECHANISM_VIEWS;

export function mechanismViewKey(raw: string | undefined): MechanismViewKey {
  return raw && raw in MECHANISM_VIEWS ? (raw as MechanismViewKey) : "compile";
}
