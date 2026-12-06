<script setup lang="ts">
import { useChatStore } from "@/stores/chat";
import { useHistoryStore } from "@/stores/history";

const chat = useChatStore();
const history = useHistoryStore();

defineEmits<{ open: [sessionId: string]; fresh: [void] }>();

function clock(at: number): string {
  return new Date(at).toLocaleString(undefined, { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

const STOP_LABELS: Record<string, string> = {
  answered: "已回答",
  needs_approval: "待审批",
  needs_clarification: "待澄清",
  refused: "已拒绝",
  ungrounded: "未溯源",
  cancelled: "已取消",
};
</script>

<template>
  <nav class="rail" aria-label="会话历史">
    <button class="new" @click="$emit('fresh')">＋ 新对话</button>
    <ul>
      <li
        v-for="entry in history.sessions"
        :key="entry.id"
        :data-active="entry.id === chat.sessionId ? 'yes' : 'no'"
      >
        <button class="entry" @click="$emit('open', entry.id)">
          <span class="title">{{ entry.title || "（未命名会话）" }}</span>
          <span class="meta muted">
            {{ STOP_LABELS[entry.stopped ?? ""] ?? entry.stopped ?? "…" }} · {{ clock(entry.at) }}
          </span>
        </button>
        <button class="forget" aria-label="移除" @click="history.forget(entry.id)">×</button>
      </li>
    </ul>
    <p v-if="!history.sessions.length" class="muted empty">还没有会话。提问即开始。</p>
  </nav>
</template>

<style scoped>
.rail {
  width: 232px;
  flex: none;
  border-right: 1px solid var(--line);
  background: var(--paper);
  display: flex;
  flex-direction: column;
  padding: 10px 8px;
  gap: 8px;
  overflow-y: auto;
}
.new {
  width: 100%;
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
  border-radius: 6px;
}
li[data-active="yes"] {
  background: var(--wash);
}
.entry {
  flex: 1;
  min-width: 0;
  background: none;
  border: none;
  color: var(--ink);
  text-align: left;
  padding: 6px 8px;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.title {
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.meta {
  font-size: 11.5px;
}
.forget {
  background: none;
  border: none;
  color: var(--muted);
  padding: 0 8px;
  cursor: pointer;
  font-size: 14px;
}
.forget:hover {
  color: var(--bad);
}
.empty {
  padding: 8px;
}
</style>
