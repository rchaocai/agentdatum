<script setup lang="ts">
import { onBeforeUnmount, ref } from "vue";

import { stopLabel } from "@/ui/labels";
import Icon from "@/ui/Icon.vue";
import { useChatStore } from "@/stores/chat";
import { useHistoryStore } from "@/stores/history";

const chat = useChatStore();
const history = useHistoryStore();

defineEmits<{ open: [sessionId: string]; fresh: [void] }>();

function clock(at: number): string {
  return new Date(at).toLocaleString(undefined, {
    year: "2-digit",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

// Removal is one stray click away from losing the only local pointer
// to a session — the first click arms a confirm that reverts itself.
const confirming = ref<string | null>(null);
let revertTimer: ReturnType<typeof setTimeout> | undefined;

function forget(id: string): void {
  if (confirming.value === id) {
    confirming.value = null;
    clearTimeout(revertTimer);
    history.forget(id);
    return;
  }
  confirming.value = id;
  clearTimeout(revertTimer);
  revertTimer = setTimeout(() => {
    confirming.value = null;
  }, 4000);
}

onBeforeUnmount(() => clearTimeout(revertTimer));
</script>

<template>
  <nav class="rail" aria-label="会话历史">
    <button class="new" @click="$emit('fresh')">
      <Icon name="plus" :size="14" /> 新对话
    </button>
    <ul>
      <li
        v-for="entry in history.sessions"
        :key="entry.id"
        :data-active="entry.id === chat.sessionId ? 'yes' : 'no'"
      >
        <button class="entry" @click="$emit('open', entry.id)">
          <span class="title">{{ entry.title || "（未命名会话）" }}</span>
          <span class="meta muted mono">
            {{ stopLabel(entry.stopped) }} · {{ clock(entry.at) }}
          </span>
        </button>
        <button
          class="forget"
          :class="{ arm: confirming === entry.id }"
          :data-confirming="confirming === entry.id ? 'yes' : 'no'"
          :aria-label="confirming === entry.id ? '确认移除' : '移除'"
          :title="confirming === entry.id ? '再次点击确认移除' : '从列表移除'"
          @click.stop="forget(entry.id)"
        >
          {{ confirming === entry.id ? "确认移除？" : "×" }}
        </button>
      </li>
    </ul>
    <p v-if="!history.sessions.length" class="muted empty">还没有会话。提问即开始。</p>
  </nav>
</template>

<style scoped>
.rail {
  width: 232px;
  flex: none;
  height: 100%;
  border-right: 1px solid var(--line);
  background: var(--surface-1);
  display: flex;
  flex-direction: column;
  padding: 12px 8px;
  gap: 10px;
  overflow-y: auto;
}
.new {
  width: 100%;
  justify-content: center;
  background: transparent;
  border: 1px dashed rgba(242, 163, 60, 0.45);
  color: var(--accent);
  font-size: var(--text-md);
  border-radius: var(--r-2);
}
.new:hover {
  background: var(--accent-dim);
  border-style: solid;
}
ul {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
li {
  display: flex;
  align-items: stretch;
  border-radius: var(--r-2);
  border-left: 2px solid transparent;
}
li[data-active="yes"] {
  background: var(--accent-dim);
  border-left-color: var(--accent);
}
li[data-active="yes"] .title {
  color: var(--ink);
}
.entry {
  flex: 1;
  min-width: 0;
  background: none;
  border: none;
  color: var(--ink-2);
  text-align: left;
  padding: 6px 8px;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.entry:hover {
  background: var(--surface-2);
}
li[data-active="yes"] .entry:hover {
  background: transparent;
}
.title {
  font-size: var(--text-md);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.meta {
  font-size: var(--text-xs);
  font-family: var(--font-mono);
}
.forget {
  background: none;
  border: none;
  color: var(--faint);
  padding: 0 8px;
  cursor: pointer;
  font-size: 14px;
  flex: none;
}
.forget:hover {
  color: var(--bad);
}
.forget[data-confirming="yes"] {
  color: var(--bad);
  font-size: var(--text-xs);
  white-space: nowrap;
  animation: arm-in 0.15s ease;
}
@keyframes arm-in {
  from {
    opacity: 0;
  }
  to {
    opacity: 1;
  }
}
.empty {
  padding: 8px;
}
</style>
