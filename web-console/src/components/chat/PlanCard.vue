<script setup lang="ts">
import type { PlanBlock, PlanStep } from "@/chat/types";

defineProps<{ block: PlanBlock }>();

const MARKS: Record<PlanStep["status"], string> = {
  pending: "○",
  running: "◐",
  done: "●",
  error: "✕",
};
</script>

<template>
  <section class="plan">
    <header>
      <span class="title">执行计划 · {{ block.steps.length }} 步</span>
      <span v-if="block.version > 1" class="muted">v{{ block.version }}</span>
    </header>
    <p v-if="block.route_reason" class="muted reason">判定：{{ block.route_reason }}</p>
    <ol>
      <li v-for="(step, index) in block.steps" :key="step.id" :data-status="step.status">
        <span class="mark" aria-hidden="true">{{ MARKS[step.status] }}</span>
        <span class="no">{{ index + 1 }}.</span>
        <span class="body">
          <span class="goal">{{ step.goal || step.id }}</span>
          <span v-if="step.depends_on.length" class="muted detail">
            依赖 {{ step.depends_on.join("、") }}
          </span>
          <span v-if="step.answer" class="muted detail answer">
            {{ step.answer.slice(0, 160) }}
          </span>
        </span>
      </li>
    </ol>
    <p v-for="revision in block.revisions" :key="revision.version" class="muted revision">
      重规划 v{{ revision.version }}：步骤 {{ revision.failed_step }} 未通过，重写
      {{ revision.rewritten.join("、") || "后续步骤" }}
    </p>
  </section>
</template>

<style scoped>
.plan {
  margin: 4px 0 10px;
  padding: 8px 12px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--paper);
}
header {
  display: flex;
  gap: 8px;
  align-items: baseline;
  margin-bottom: 6px;
  font-size: 12.5px;
}
.title {
  font-weight: 600;
}
.reason {
  margin: 0 0 6px;
  font-size: 11.5px;
}
ol {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
}
li {
  display: flex;
  gap: 7px;
  align-items: flex-start;
  font-size: 12.5px;
}
.mark {
  width: 13px;
  color: var(--muted);
}
li[data-status="running"] .mark {
  color: var(--accent);
}
li[data-status="done"] .mark {
  color: var(--ok);
}
li[data-status="error"] .mark {
  color: var(--bad);
}
.no {
  color: var(--muted);
}
.body {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.goal {
  word-break: break-word;
}
.detail {
  font-size: 11.5px;
}
.answer {
  white-space: pre-wrap;
}
.revision {
  margin: 6px 0 0;
  font-size: 11.5px;
  color: var(--warn);
}
</style>
