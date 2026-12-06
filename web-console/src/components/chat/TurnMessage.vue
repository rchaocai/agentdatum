<script setup lang="ts">
import type { TurnBlock } from "@/chat/types";
import ToolCard from "./ToolCard.vue";

defineProps<{ turn: TurnBlock }>();
</script>

<template>
  <section class="turn" :data-phase="turn.phase">
    <header class="status">
      <span v-if="turn.phase === 'thinking'" class="spinner" aria-hidden="true" />
      <span class="state">{{ turn.statusText }}</span>
      <span v-if="turn.route && turn.route.task_class !== '-'" class="route">· {{ turn.route.task_class }} → {{ turn.route.tier }}</span>
      <span v-if="turn.budget" class="muted">· {{ turn.budget }}</span>
    </header>
    <ToolCard v-for="tool in turn.tools" :key="tool.id" :tool="tool" />
    <details v-if="turn.rawEvents.length" class="raw">
      <summary class="muted">原始事件 {{ turn.rawEvents.length }} 条</summary>
      <ol>
        <li v-for="(raw, index) in turn.rawEvents" :key="index" class="muted">
          #{{ raw.seq }} {{ raw.kind }}
        </li>
      </ol>
    </details>
  </section>
</template>

<style scoped>
.turn {
  margin: 2px 0 8px;
}
.status {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--muted);
  margin-bottom: 4px;
}
.turn[data-phase="thinking"] .state {
  color: var(--accent);
}
.route {
  font-size: 12px;
}
.spinner {
  width: 10px;
  height: 10px;
  border: 2px solid var(--line);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: spin 0.9s linear infinite;
}
.raw {
  margin-top: 6px;
  font-size: 12px;
}
.raw ol {
  margin: 4px 0;
  max-height: 200px;
  overflow: auto;
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
