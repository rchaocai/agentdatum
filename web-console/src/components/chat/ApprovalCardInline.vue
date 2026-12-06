<script setup lang="ts">
import type { ApprovalTicket } from "@/api/types";

defineProps<{
  ticket: ApprovalTicket;
  state: "pending" | "granted" | "denied" | "expired";
  busy: boolean;
}>();
defineEmits<{ decision: [choice: "approve" | "deny"] }>();
</script>

<template>
  <aside class="approval" :data-state="state">
    <header>
      <strong>{{ state === "pending" ? "待决审批" : state === "granted" ? "已批准" : state === "denied" ? "已拒绝" : "已过期" }}</strong>
      <span class="muted">{{ ticket.rule }} · {{ ticket.tool }}</span>
    </header>
    <dl>
      <dt>动作</dt>
      <dd>{{ ticket.action }}</dd>
      <dt>主体</dt>
      <dd>{{ ticket.subject }}（{{ ticket.actor }}）</dd>
      <dt>理由</dt>
      <dd>{{ ticket.reason || "（未说明）" }}</dd>
      <dt>审批人</dt>
      <dd>{{ ticket.approvers.join("、") || "（未声明）" }}</dd>
    </dl>
    <footer v-if="state === 'pending'">
      <button :disabled="busy" @click="$emit('decision', 'approve')">批准</button>
      <button class="secondary" :disabled="busy" @click="$emit('decision', 'deny')">拒绝</button>
    </footer>
  </aside>
</template>

<style scoped>
.approval {
  border: 1px solid var(--warn);
  border-radius: 8px;
  background: var(--paper);
  padding: 10px 14px;
  margin: 8px 0;
  max-width: 560px;
}
.approval[data-state="granted"] {
  border-color: var(--ok);
}
.approval[data-state="denied"],
.approval[data-state="expired"] {
  border-color: var(--bad);
  opacity: 0.85;
}
header {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 6px;
}
dl {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 2px 12px;
  margin: 0 0 8px;
  font-size: 13px;
}
dt {
  color: var(--muted);
}
dd {
  margin: 0;
  word-break: break-all;
}
footer {
  display: flex;
  gap: 8px;
}
</style>
