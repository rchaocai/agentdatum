<script setup lang="ts">
import { computed, ref, watch } from "vue";

import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";

const emit = defineEmits<{ send: [payload: { question: string; idempotencyKey?: string }] }>();

const auth = useAuthStore();
const chat = useChatStore();
const el = ref<HTMLTextAreaElement | null>(null);

const profiles = computed(() => auth.meta?.profiles ?? [chat.composer.profile]);

// meta 到达后若默认 profile 不在服务端列表里（如 BIRD 部署只有
// bird_semantic），跟随列表第一个，否则提交的形态名会被服务端拒绝
watch(profiles, (names) => {
  if (names.length && !names.includes(chat.composer.profile)) {
    chat.composer.profile = names[0];
  }
});
const contexts = computed(() => auth.meta?.contexts ?? {});
const plans = computed(() => auth.meta?.plans ?? ["auto", "plan", "single"]);
const planEnabled = computed(() => auth.meta?.plan_enabled ?? true);
const canSend = computed(() => chat.composer.draft.trim().length > 0 && !chat.streaming);

function contextLabel(name: string): string {
  const preset = contexts.value[name];
  return preset ? `${name} · ${preset.max_turns}轮` : name;
}

function send(): void {
  if (!canSend.value) return;
  const question = chat.composer.draft.trim();
  chat.composer.draft = "";
  emit("send", {
    question,
    // The idempotency key is minted per send: one key, one request —
    // a retry of the same key must carry the same body, which the
    // caller guarantees by not editing the sent text.
    idempotencyKey: chat.composer.idempotent ? crypto.randomUUID() : undefined,
  });
}

function onKey(event: KeyboardEvent): void {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    send();
  }
}

function grow(): void {
  const node = el.value;
  if (!node) return;
  node.style.height = "auto";
  node.style.height = `${Math.min(node.scrollHeight, 160)}px`;
}
</script>

<template>
  <footer class="composer">
    <div class="controls">
      <select v-model="chat.composer.profile" aria-label="形态">
        <option v-for="name in profiles" :key="name" :value="name">{{ name }}</option>
      </select>
      <select v-model="chat.composer.tier" aria-label="档位">
        <option value="auto">auto</option>
        <option value="weak">weak</option>
        <option value="strong">strong</option>
      </select>
      <select v-model="chat.composer.context" aria-label="预算">
        <option v-for="name in Object.keys(contexts)" :key="name" :value="name">
          {{ contextLabel(name) }}
        </option>
        <option v-if="!Object.keys(contexts).length" value="600k">600k</option>
      </select>
      <select v-model="chat.composer.plan" aria-label="规划" :disabled="!planEnabled">
        <option value="auto">自动规划</option>
        <option value="plan">强制规划</option>
        <option value="single">强制单步</option>
      </select>
      <label class="muted"><input v-model="chat.composer.idempotent" type="checkbox" /> 幂等键</label>
      <span class="muted hint">Enter 发送 · Shift+Enter 换行</span>
    </div>
    <div class="row">
      <textarea
        ref="el"
        v-model="chat.composer.draft"
        rows="1"
        placeholder="问一个数据问题…"
        @keydown="onKey"
        @input="grow"
      />
      <button :disabled="!canSend" @click="send">发送</button>
    </div>
  </footer>
</template>

<style scoped>
.composer {
  border-top: 1px solid var(--line);
  background: var(--paper);
  padding: 10px 8% 14px;
}
.controls {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
  font-size: 13px;
}
.controls select {
  padding: 3px 6px;
  font-size: 13px;
}
.controls label {
  display: flex;
  align-items: center;
  gap: 4px;
}
.hint {
  margin-left: auto;
}
.row {
  display: flex;
  gap: 8px;
  align-items: flex-end;
}
textarea {
  flex: 1;
  resize: none;
  max-height: 160px;
  font: inherit;
  line-height: 1.5;
}
</style>
