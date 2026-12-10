<script setup lang="ts">
import type { PlanBlock } from "@/chat/types";
import Icon from "@/ui/Icon.vue";
import CopyButton from "@/ui/CopyButton.vue";

defineProps<{ block: PlanBlock }>();
</script>

<template>
  <section class="plan">
    <header>
      <Icon name="branch" :size="13" class="title-mark" />
      <span class="title">执行计划 · {{ block.steps.length }} 步</span>
      <span v-if="block.version > 1" class="version mono">v{{ block.version }}</span>
    </header>
    <p v-if="block.route_reason" class="muted reason">判定：{{ block.route_reason }}</p>
    <ol>
      <li v-for="(step, index) in block.steps" :key="step.id" :data-status="step.status">
        <span class="mark" aria-hidden="true">
          <span v-if="step.status === 'pending'" class="ring" />
          <span v-else-if="step.status === 'running'" class="ring spin" />
          <Icon v-else-if="step.status === 'done'" name="check" :size="13" class="done-mark" />
          <Icon v-else name="close" :size="13" class="error-mark" />
        </span>
        <span class="no mono">{{ index + 1 }}.</span>
        <span class="body">
          <span class="goal">{{ step.goal || step.id }}</span>
          <span v-if="step.depends_on.length" class="muted detail">
            依赖 {{ step.depends_on.join("、") }}
          </span>
          <span v-if="step.session" class="muted detail sub">
            子会话 <code class="mono">{{ step.session }}</code>
            <CopyButton :text="step.session" label="复制子会话 ID" />
          </span>
          <span v-if="step.answer" class="muted detail answer">
            {{ step.answer.slice(0, 160) }}
          </span>
        </span>
      </li>
    </ol>
    <p v-for="revision in block.revisions" :key="revision.version" class="revision">
      重规划 v{{ revision.version }}：步骤 {{ revision.failed_step }} 未通过，重写
      {{ revision.rewritten.join("、") || "后续步骤" }}
    </p>
  </section>
</template>

<style scoped>
.plan {
  margin: 4px 0 10px;
  padding: 10px 14px;
  border: 1px solid var(--line);
  border-left: 2px solid var(--line-strong);
  border-radius: var(--r-3);
  background: var(--surface-1);
}
header {
  display: flex;
  gap: 7px;
  align-items: center;
  margin-bottom: 6px;
  font-size: var(--text-sm);
}
.title-mark {
  color: var(--accent);
}
.title {
  font-weight: 600;
}
.version {
  color: var(--info);
  font-size: var(--text-xs);
}
.reason {
  margin: 0 0 6px;
  font-size: var(--text-xs);
}
ol {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
li {
  display: flex;
  gap: 8px;
  align-items: flex-start;
  font-size: var(--text-sm);
}
.mark {
  width: 14px;
  flex: none;
  display: inline-flex;
  justify-content: center;
  padding-top: 2px;
  color: var(--faint);
}
.ring {
  width: 9px;
  height: 9px;
  border: 1.5px solid var(--faint);
  border-radius: 50%;
}
li[data-status="running"] .ring {
  border-color: var(--accent);
  border-top-color: transparent;
  animation: spin 0.9s linear infinite;
}
li[data-status="done"] .done-mark {
  color: var(--ok);
}
li[data-status="error"] .error-mark {
  color: var(--bad);
}
.no {
  color: var(--faint);
  padding-top: 1px;
}
.body {
  display: flex;
  flex-direction: column;
  min-width: 0;
  gap: 1px;
}
.goal {
  word-break: break-word;
  color: var(--ink);
}
.detail {
  font-size: var(--text-xs);
}
.sub {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.sub code {
  background: var(--surface-2);
  padding: 0 5px;
  border-radius: var(--r-1);
}
.answer {
  white-space: pre-wrap;
  color: var(--muted);
}
.revision {
  margin: 8px 0 0;
  font-size: var(--text-xs);
  color: var(--warn);
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
