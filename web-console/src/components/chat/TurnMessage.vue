<script setup lang="ts">
import { computed, ref } from "vue";

import type { TurnBlock } from "@/chat/types";
import Icon from "@/ui/Icon.vue";
import ToolCard from "./ToolCard.vue";

const props = defineProps<{ turn: TurnBlock }>();

// Click a raw event to inspect its payload — the progress view is not
// the audit view, but a curious operator should not need trace replay
// to see one event's JSON.
const openRaw = ref<number | null>(null);

function toggleRaw(seq: number): void {
  openRaw.value = openRaw.value === seq ? null : seq;
}

function payloadOf(seq: number): string {
  const raw = props.turn.rawEvents.find((e) => e.seq === seq);
  return raw ? JSON.stringify(raw.payload, null, 2) : "";
}

const routeLine = computed(() => {
  const route = props.turn.route;
  if (!route || route.task_class === "-") return "";
  return `${route.task_class} → ${route.tier}`;
});
</script>

<template>
  <section class="turn" :data-phase="turn.phase">
    <header class="status">
      <span v-if="turn.phase === 'thinking'" class="spinner" aria-hidden="true" />
      <span class="state">{{ turn.statusText }}</span>
      <span v-if="routeLine" class="route mono">{{ routeLine }}</span>
      <span v-if="turn.budget" class="budget mono">{{ turn.budget }}</span>
    </header>
    <ToolCard v-for="tool in turn.tools" :key="tool.id" :tool="tool" />
    <details v-if="turn.rawEvents.length" class="raw">
      <summary class="muted">
        <Icon name="chevron-right" :size="12" class="chev" />
        原始事件 {{ turn.rawEvents.length }} 条
      </summary>
      <ul>
        <li v-for="(raw, index) in turn.rawEvents" :key="index">
          <button
            type="button"
            class="raw-row"
            :data-open="openRaw === raw.seq ? 'yes' : 'no'"
            @click="toggleRaw(raw.seq)"
          >
            <span class="mono seq">#{{ raw.seq }}</span>
            <span class="mono kind">{{ raw.kind }}</span>
          </button>
          <pre v-if="openRaw === raw.seq" class="out payload">{{ payloadOf(raw.seq) }}</pre>
        </li>
      </ul>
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
  gap: 8px;
  font-size: var(--text-sm);
  color: var(--ink-2);
  margin-bottom: 5px;
}
.turn[data-phase="thinking"] .state {
  color: var(--accent);
}
.route {
  font-size: var(--text-xs);
  color: var(--info);
}
.budget {
  font-size: var(--text-xs);
  color: var(--faint);
}
.spinner {
  width: 10px;
  height: 10px;
  border: 2px solid var(--line);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: spin 0.9s linear infinite;
  flex: none;
}
.raw {
  margin-top: 6px;
  font-size: var(--text-sm);
}
.raw summary {
  cursor: pointer;
  list-style: none;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--faint);
}
.raw summary::-webkit-details-marker {
  display: none;
}
.raw summary:hover {
  color: var(--muted);
}
.raw details[open] summary .chev,
.raw[open] summary .chev {
  transform: rotate(90deg);
}
.chev {
  transition: transform 0.15s ease;
}
.raw ul {
  list-style: none;
  margin: 4px 0 0;
  padding: 0;
  max-height: 260px;
  overflow: auto;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.raw-row {
  display: flex;
  gap: 8px;
  width: 100%;
  text-align: left;
  border: none;
  background: transparent;
  color: var(--muted);
  padding: 2px 8px;
  border-radius: var(--r-1);
  cursor: pointer;
  font-size: var(--text-xs);
}
.raw-row:hover {
  background: var(--surface-2);
  color: var(--ink-2);
}
.raw-row[data-open="yes"] {
  background: var(--accent-dim);
  color: var(--accent);
}
.seq {
  color: var(--faint);
  flex: none;
}
.payload {
  margin: 2px 0 4px 24px;
  max-height: 180px;
  font-size: var(--text-xs);
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
