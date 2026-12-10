<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";

import type { ApprovalTicket } from "@/api/types";
import Icon from "@/ui/Icon.vue";

const props = defineProps<{
  ticket: ApprovalTicket;
  state: "pending" | "granted" | "denied" | "expired";
  busy: boolean;
}>();
defineEmits<{ decision: [choice: "approve" | "deny"] }>();

// The ticket carries a TTL; pending decisions show the countdown so
// "expired" never arrives as a surprise.
const now = ref(Date.now());
let timer: ReturnType<typeof setInterval> | undefined;

onMounted(() => {
  timer = setInterval(() => {
    now.value = Date.now();
  }, 1000);
});
onBeforeUnmount(() => clearInterval(timer));

const remainMs = computed(
  () => new Date(props.ticket.expires_at).getTime() - now.value,
);
const remain = computed(() => {
  if (!Number.isFinite(remainMs.value)) return "--:--";
  const total = Math.max(0, Math.floor(remainMs.value / 1000));
  const minutes = String(Math.floor(total / 60)).padStart(2, "0");
  const seconds = String(total % 60).padStart(2, "0");
  return `${minutes}:${seconds}`;
});
const urgent = computed(
  () => props.state === "pending" && Number.isFinite(remainMs.value) && remainMs.value < 60_000,
);

const requestedAt = computed(() =>
  new Date(props.ticket.requested_at).toLocaleString(undefined, {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }),
);

const STATE_LABELS: Record<typeof props.state, string> = {
  pending: "待决审批",
  granted: "已批准",
  denied: "已拒绝",
  expired: "已过期",
};
</script>

<template>
  <aside class="approval" :data-state="state">
    <header>
      <span class="head-left">
        <Icon :name="state === 'pending' ? 'shield' : state === 'granted' ? 'check' : 'close'" :size="14" />
        <strong>{{ STATE_LABELS[state] }}</strong>
      </span>
      <span class="muted mono">{{ ticket.rule }} · {{ ticket.tool }}</span>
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
      <dt>请求时间</dt>
      <dd class="mono">{{ requestedAt }}</dd>
    </dl>
    <footer v-if="state === 'pending'">
      <span class="countdown mono" :data-urgent="urgent ? 'yes' : 'no'" title="审批票据的剩余有效期">
        <Icon name="clock" :size="12" />
        {{ remainMs <= 0 ? "已到时限" : remain }}
      </span>
      <span class="actions">
        <button
          class="primary"
          :disabled="busy"
          :title="busy ? '本轮仍在处理，结束后即可审批' : undefined"
          @click="$emit('decision', 'approve')"
        >批准</button>
        <button
          class="secondary"
          :disabled="busy"
          :title="busy ? '本轮仍在处理，结束后即可审批' : undefined"
          @click="$emit('decision', 'deny')"
        >拒绝</button>
      </span>
    </footer>
  </aside>
</template>

<style scoped>
.approval {
  border: 1px solid rgba(227, 195, 92, 0.45);
  border-left: 2px solid var(--warn);
  border-radius: var(--r-3);
  background: var(--surface-1);
  padding: 10px 14px;
  margin: 8px 0;
  max-width: 560px;
}
.approval[data-state="granted"] {
  border-color: rgba(70, 181, 127, 0.4);
  border-left-color: var(--ok);
}
.approval[data-state="denied"],
.approval[data-state="expired"] {
  border-color: rgba(224, 93, 93, 0.4);
  border-left-color: var(--bad);
  opacity: 0.85;
}
header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
  font-size: var(--text-md);
}
.head-left {
  display: inline-flex;
  align-items: center;
  gap: 7px;
}
.approval[data-state="pending"] .head-left svg {
  color: var(--warn);
}
.approval[data-state="granted"] .head-left svg {
  color: var(--ok);
}
.approval[data-state="denied"] .head-left svg,
.approval[data-state="expired"] .head-left svg {
  color: var(--bad);
}
dl {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 2px 14px;
  margin: 0 0 8px;
  font-size: var(--text-md);
}
dt {
  color: var(--faint);
}
dd {
  margin: 0;
  word-break: break-all;
}
footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.countdown {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: var(--text-sm);
  color: var(--warn);
}
.countdown[data-urgent="yes"] {
  color: var(--bad);
}
.actions {
  display: inline-flex;
  gap: 8px;
}
</style>
