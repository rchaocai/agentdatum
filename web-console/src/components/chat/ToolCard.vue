<script setup lang="ts">
import { computed } from "vue";

import type { ToolBlock } from "@/chat/types";

const props = defineProps<{ tool: ToolBlock }>();

const summary = computed(() => {
  const args = props.tool.args as Record<string, unknown> | null;
  const raw =
    args && typeof args.sql === "string"
      ? args.sql.replace(/\s+/g, " ")
      : JSON.stringify(args ?? {});
  const text = raw === "{}" ? "" : raw;
  return text.length > 96 ? `${text.slice(0, 96)}…` : text;
});

const output = computed(() => {
  if (typeof props.tool.output === "string") return props.tool.output.slice(0, 600);
  if (props.tool.output == null) return "";
  return JSON.stringify(props.tool.output, null, 2).slice(0, 600);
});
</script>

<template>
  <details class="tool" :data-status="tool.status">
    <summary>
      <span class="dot" aria-hidden="true" />
      <span class="name">{{ tool.name }}</span>
      <span class="args muted">{{ summary }}</span>
    </summary>
    <div class="body">
      <pre class="args-json">{{ tool.args == null ? "（无参数）" : JSON.stringify(tool.args, null, 2) }}</pre>
      <pre v-if="output" class="out">{{ output }}</pre>
      <p v-if="tool.error" class="bad">
        {{ tool.error.kind ?? "error" }}: {{ tool.error.message ?? "" }}
      </p>
    </div>
  </details>
</template>

<style scoped>
.tool {
  border: 1px solid var(--line);
  border-radius: 6px;
  background: var(--paper);
  margin: 4px 0;
  font-size: 13px;
}
summary {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 10px;
  cursor: pointer;
  list-style: none;
}
summary::-webkit-details-marker {
  display: none;
}
.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: none;
  background: var(--muted);
}
.tool[data-status="running"] .dot {
  background: var(--accent);
  animation: pulse 1s infinite;
}
.tool[data-status="ok"] .dot {
  background: var(--ok);
}
.tool[data-status="error"] .dot {
  background: var(--bad);
}
.name {
  font-weight: 600;
  white-space: nowrap;
}
.args {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: ui-monospace, Menlo, monospace;
}
.body {
  border-top: 1px solid var(--line);
  padding: 8px 10px;
}
pre {
  margin: 0 0 6px;
  white-space: pre-wrap;
  word-break: break-all;
  font: 12px/1.5 ui-monospace, Menlo, monospace;
}
@keyframes pulse {
  50% {
    opacity: 0.35;
  }
}
</style>
