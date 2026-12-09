<script setup lang="ts">
import { computed, ref, watch } from "vue";

import { fetchSkill, fetchSkills } from "@/api/client";
import type { SkillInfo } from "@/api/types";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";

const emit = defineEmits<{
  send: [payload: { question: string; idempotencyKey?: string; display?: string }];
}>();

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

// ---------------------------------------------------------------------------
// 斜杠技能：`/` 打开技能面板，选中后带参数发送；发送时把技能正文展开成
// 提示词（$ARGUMENTS 替换为参数），与 Claude Code 的命令展开同一形态。
// ---------------------------------------------------------------------------

const skills = ref<SkillInfo[]>([]);
const picked = ref<string | null>(null);
const highlight = ref(0);
const expandError = ref("");

async function loadSkills(): Promise<void> {
  if (skills.value.length || !auth.meta?.skills?.length) return;
  try {
    const listing = await fetchSkills(auth.credential);
    skills.value = listing.skills;
  } catch {
    // 面板拿不到清单就保持空：输入框退化为纯文本，不阻塞提问
  }
}

const paletteQuery = computed(() => {
  if (!chat.composer.draft.startsWith("/") || picked.value) return "";
  return chat.composer.draft.slice(1).trim().toLowerCase();
});

const paletteOpen = computed(
  () => chat.composer.draft.startsWith("/") && !picked.value && skills.value.length > 0,
);

const matches = computed(() => {
  const q = paletteQuery.value;
  const pool = skills.value;
  if (!q) return pool;
  return pool.filter(
    (s) => s.name.includes(q) || s.description.includes(q) || s.when_to_use.includes(q),
  );
});

watch(
  () => chat.composer.draft,
  (draft) => {
    if (!draft.startsWith("/")) picked.value = null;
    highlight.value = 0;
    if (draft.startsWith("/")) void loadSkills();
  },
);

function pick(skill: SkillInfo): void {
  picked.value = skill.name;
  chat.composer.draft = `/${skill.name} `;
  expandError.value = "";
  el.value?.focus();
}

function onKey(event: KeyboardEvent): void {
  if (paletteOpen.value && matches.value.length) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      highlight.value = (highlight.value + 1) % matches.value.length;
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      highlight.value = (highlight.value - 1 + matches.value.length) % matches.value.length;
      return;
    }
    if (event.key === "Enter" || event.key === "Tab") {
      event.preventDefault();
      pick(matches.value[highlight.value]!);
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      chat.composer.draft = "";
      return;
    }
  }
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    void send();
  }
}

async function send(): Promise<void> {
  if (!canSend.value) return;
  let question = chat.composer.draft.trim();
  let display: string | undefined;
  chat.composer.draft = "";
  const slash = /^\/([a-z0-9-]+)\s*([\s\S]*)$/.exec(question);
  if (slash) {
    const [, name, args] = slash;
    const known = picked.value === name || skills.value.some((s) => s.name === name);
    if (known) {
      display = question;
      try {
        const skill = await fetchSkill(name, auth.credential);
        if (!skill.body) throw new Error("empty skill body");
        // 正文即提示词：$ARGUMENTS 替换为参数；参数为空时正文里
        // "未给出则…"的分支文字自然生效。
        question = skill.body.replace("$ARGUMENTS", args.trim());
      } catch {
        expandError.value = `技能 ${name} 的正文加载失败，请重试`;
        chat.composer.draft = question;
        return;
      }
    }
  }
  picked.value = null;
  emit("send", {
    question,
    display,
    // The idempotency key is minted per send: one key, one request —
    // a retry of the same key must carry the same body, which the
    // caller guarantees by not editing the sent text.
    idempotencyKey: chat.composer.idempotent ? crypto.randomUUID() : undefined,
  });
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
      <span class="muted hint">Enter 发送 · Shift+Enter 换行 · / 调用技能</span>
    </div>
    <div class="row">
      <div class="input-wrap">
        <div v-if="paletteOpen && matches.length" class="palette">
          <button
            v-for="(skill, i) in matches"
            :key="skill.name"
            type="button"
            :data-active="i === highlight ? 'yes' : 'no'"
            :title="`${skill.description}${skill.when_to_use ? `\n适用：${skill.when_to_use}` : ''}`"
            @click="pick(skill)"
          >
            <span class="cmd">/{{ skill.name }}</span>
            <span class="desc">{{ skill.description }}</span>
          </button>
        </div>
        <p v-if="expandError" class="bad">{{ expandError }}</p>
        <textarea
          ref="el"
          v-model="chat.composer.draft"
          rows="1"
          placeholder="请输入你的需求，/ 调用技能"
          @keydown="onKey"
          @input="grow"
        />
      </div>
      <button :disabled="!canSend" @click="send()">发送</button>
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
.input-wrap {
  flex: 1;
  position: relative;
}
.palette {
  position: absolute;
  bottom: calc(100% + 6px);
  left: 0;
  right: 0;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 8px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.12);
  padding: 4px;
  z-index: 10;
  max-height: 280px;
  overflow-y: auto;
}
.palette button {
  display: flex;
  align-items: baseline;
  gap: 10px;
  width: 100%;
  text-align: left;
  border: none;
  background: transparent;
  color: var(--ink);
  padding: 7px 10px;
  border-radius: 6px;
  cursor: pointer;
  font: inherit;
  font-size: 13px;
}
.palette button[data-active="yes"] {
  background: var(--wash);
}
.palette .cmd {
  color: var(--accent);
  font-weight: 600;
  flex: none;
}
.palette .desc {
  color: var(--muted);
  font-size: 12.5px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.bad {
  color: var(--bad);
  margin: 0 0 6px;
  font-size: 13px;
}
textarea {
  display: block;
  width: 100%;
  resize: none;
  max-height: 160px;
  font: inherit;
  line-height: 1.5;
}
</style>
