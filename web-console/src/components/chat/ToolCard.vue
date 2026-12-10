<script setup lang="ts">
import { computed, ref } from "vue";

import type { ToolBlock } from "@/chat/types";
import CopyButton from "@/ui/CopyButton.vue";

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

const outputFull = computed(() => {
  if (typeof props.tool.output === "string") return props.tool.output;
  if (props.tool.output == null) return "";
  return JSON.stringify(props.tool.output, null, 2);
});

// Long outputs start clipped with an explicit expand control — the
// full text stays one click away instead of being lost to a cap.
const CLIP = 600;
const expanded = ref(false);
const clipped = computed(() => outputFull.value.length > CLIP);
const output = computed(() =>
  expanded.value || !clipped.value
    ? outputFull.value
    : outputFull.value.slice(0, CLIP),
);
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
      <template v-if="output">
        <div class="out-head">
          <span class="muted">输出</span>
          <CopyButton :text="outputFull" label="复制输出" />
        </div>
        <pre class="out">{{ output }}</pre>
        <button
          v-if="clipped"
          type="button"
          class="expand"
          @click.prevent="expanded = !expanded"
        >
          {{ expanded ? "收起" : `展开全部 ${outputFull.length} 字符` }}
        </button>
      </template>
      <p v-if="tool.error" class="bad">
        {{ tool.error.kind ?? "error" }}: {{ tool.error.message ?? "" }}
      </p>
    </div>
  </details>
</template>

<style scoped>
.tool {
  border: 1px solid var(--line);
  border-radius: var(--r-2);
  background: var(--surface-1);
  margin: 4px 0;
  font-size: var(--text-md);
}
summary {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  cursor: pointer;
  list-style: none;
}
summary::-webkit-details-marker {
  display: none;
}
summary:hover {
  background: var(--surface-2);
}
.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: none;
  background: var(--faint);
}
.tool[data-status="running"] .dot {
  background: var(--accent);
  box-shadow: var(--glow-accent);
  animation: pulse 1s infinite;
}
.tool[data-status="ok"] .dot {
  background: var(--ok);
  box-shadow: var(--glow-ok);
}
.tool[data-status="error"] .dot {
  background: var(--bad);
  box-shadow: var(--glow-bad);
}
.name {
  font-family: var(--font-mono);
  font-weight: 500;
  white-space: nowrap;
  font-size: var(--text-sm);
}
.args {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
  font-size: var(--text-xs);
}
.body {
  border-top: 1px solid var(--line);
  padding: 8px 10px;
}
.out-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin: 8px 0 4px;
}
pre {
  margin: 0 0 6px;
  white-space: pre-wrap;
  word-break: break-all;
  font: var(--text-xs)/1.5 var(--font-mono);
  color: var(--ink-2);
}
.out {
  background: var(--surface-2);
  border: 1px solid var(--line);
  border-radius: var(--r-1);
  padding: 7px 9px;
  max-height: 320px;
  overflow: auto;
}
.expand {
  border: none;
  background: none;
  color: var(--accent);
  font-size: var(--text-xs);
  padding: 0;
  cursor: pointer;
}
.expand:hover {
  text-decoration: underline;
}
@keyframes pulse {
  50% {
    opacity: 0.35;
  }
}
</style>
