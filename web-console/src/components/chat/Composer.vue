<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";

import { fetchSkill, fetchSkills } from "@/api/client";
import type { SkillInfo } from "@/api/types";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";
import Icon from "@/ui/Icon.vue";
import Popover from "@/ui/Popover.vue";

const emit = defineEmits<{
  send: [payload: { question: string; idempotencyKey?: string; display?: string }];
}>();

const auth = useAuthStore();
const chat = useChatStore();
const el = ref<HTMLTextAreaElement | null>(null);
const settingsOpen = ref(false);

function focus(): void {
  el.value?.focus();
}
defineExpose({ focus });

const profiles = computed(() => auth.meta?.profiles ?? [chat.composer.profile]);

// meta 到达后若默认 profile 不在服务端列表里（如 BIRD 部署只有
// bird_semantic），跟随列表第一个，否则提交的形态名会被服务端拒绝
watch(profiles, (names) => {
  if (names.length && !names.includes(chat.composer.profile)) {
    chat.composer.profile = names[0];
  }
});

const contexts = computed(() => auth.meta?.contexts ?? {});

// 上下预算跟随装配：当前值不在服务端预设里时，落到 default_context
//（或第一个预设），不再有硬编码的 "600k" 兜底选项
watch(contexts, (presets) => {
  const keys = Object.keys(presets);
  if (keys.length && !keys.includes(chat.composer.context)) {
    const preferred = auth.meta?.default_context;
    chat.composer.context =
      preferred && keys.includes(preferred) ? preferred : keys[0];
  }
});

const tierTitles = computed(() => auth.meta?.tiers);
const plans = computed(() => auth.meta?.plans ?? ["auto", "plan", "single"]);
const planEnabled = computed(() => auth.meta?.plan_enabled ?? true);

const PLAN_LABELS: Record<string, string> = {
  auto: "自动规划",
  plan: "强制规划",
  single: "强制单步",
};

const canSend = computed(
  () =>
    chat.composer.draft.trim().length > 0 &&
    !chat.streaming &&
    !chat.loading &&
    !chat.detached,
);

const busy = computed(() => chat.streaming || chat.loading);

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
const dismissed = ref(false);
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
  () =>
    chat.composer.draft.startsWith("/") &&
    !picked.value &&
    !dismissed.value &&
    skills.value.length > 0,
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
    if (!draft.startsWith("/")) {
      picked.value = null;
      dismissed.value = false;
    }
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
      // Esc 只收起面板：草稿是用户的工作成果，不清除。
      event.preventDefault();
      event.stopPropagation();
      dismissed.value = true;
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
  void nextTick(focus);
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
        <p v-if="expandError" class="bad expand-error">{{ expandError }}</p>
        <textarea
          ref="el"
          v-model="chat.composer.draft"
          rows="1"
          :placeholder="chat.detached ? '已断开接收——重新跟随后才能继续提问' : '请输入你的需求，/ 调用技能'"
          :disabled="chat.detached"
          @keydown="onKey"
          @input="grow"
        />
        <div class="under">
          <Popover v-model:open="settingsOpen" align="left" dir="up" :width="300">
            <template #trigger="{ open, toggle }">
              <button
                class="gear"
                type="button"
                :data-open="open ? 'yes' : 'no'"
                title="提问设置"
                @click="toggle"
              >
                <Icon name="gear" :size="13" />
                <span>{{ chat.composer.profile }} · {{ contextLabel(chat.composer.context) }}</span>
                <span v-if="chat.composer.plan !== 'auto'" class="gear-plan">
                  {{ PLAN_LABELS[chat.composer.plan] }}
                </span>
              </button>
            </template>
            <div class="settings">
              <label>形态</label>
              <select v-model="chat.composer.profile" aria-label="形态">
                <option v-for="name in profiles" :key="name" :value="name">{{ name }}</option>
              </select>
              <label>档位</label>
              <select v-model="chat.composer.tier" aria-label="档位">
                <option value="auto">自动</option>
                <option value="weak" :title="tierTitles?.weak">
                  weak<template v-if="tierTitles?.weak"> · {{ tierTitles.weak }}</template>
                </option>
                <option value="strong" :title="tierTitles?.strong">
                  strong<template v-if="tierTitles?.strong"> · {{ tierTitles.strong }}</template>
                </option>
              </select>
              <label>上下文预算</label>
              <select v-model="chat.composer.context" aria-label="预算">
                <option v-for="(preset, name) in contexts" :key="name" :value="name">
                  {{ contextLabel(name) }}
                </option>
              </select>
              <label>规划</label>
              <select
                v-model="chat.composer.plan"
                aria-label="规划"
                :disabled="!planEnabled"
                :title="planEnabled ? undefined : '当前装配未启用规划机制'"
              >
                <option v-for="p in plans" :key="p" :value="p">{{ PLAN_LABELS[p] ?? p }}</option>
              </select>
              <label class="check">
                <input v-model="chat.composer.idempotent" type="checkbox" />
                幂等键
              </label>
              <p class="muted idem-note">
                开启后每次发送生成唯一键；网络重试同一键不会重复执行提问。
              </p>
            </div>
          </Popover>
          <span class="hint">Enter 发送 · Shift+Enter 换行 · / 技能</span>
        </div>
      </div>
      <button
        v-if="busy"
        class="stop"
        type="button"
        title="停止接收（服务端继续执行，可重新跟随）"
        @click="chat.stopStream()"
      >
        <Icon name="stop" :size="13" /> 停止
      </button>
      <button v-else class="primary send" type="button" :disabled="!canSend" @click="send()">
        <Icon name="send" :size="13" /> 发送
      </button>
    </div>
  </footer>
</template>

<style scoped>
.composer {
  flex: none;
  border-top: 1px solid var(--line);
  background: var(--surface-1);
  padding: 10px 8% 12px;
}
.row {
  display: flex;
  gap: 10px;
  align-items: flex-end;
}
.input-wrap {
  flex: 1;
  position: relative;
  min-width: 0;
}
.palette {
  position: absolute;
  bottom: calc(100% + 8px);
  left: 0;
  right: 0;
  background: var(--surface-2);
  border: 1px solid var(--line-strong);
  border-radius: var(--r-3);
  box-shadow: var(--shadow-2);
  padding: 4px;
  z-index: var(--z-popover);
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
  border-radius: var(--r-2);
  cursor: pointer;
  font: inherit;
  font-size: var(--text-md);
}
.palette button[data-active="yes"] {
  background: var(--accent-dim);
}
.palette button[data-active="yes"] .cmd {
  color: var(--accent-strong);
}
.palette .cmd {
  color: var(--accent);
  font-family: var(--font-mono);
  font-weight: 600;
  flex: none;
}
.palette .desc {
  color: var(--muted);
  font-size: var(--text-sm);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.expand-error {
  margin: 0 0 6px;
  font-size: var(--text-md);
}
textarea {
  display: block;
  width: 100%;
  resize: none;
  max-height: 160px;
  font: inherit;
  line-height: 1.55;
  background: var(--surface-2);
  border-radius: var(--r-3);
  padding: 9px 12px;
}
.under {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 6px;
}
.gear {
  border: none;
  background: none;
  padding: 2px 6px;
  font-size: var(--text-xs);
  color: var(--muted);
  border-radius: var(--r-1);
}
.gear:hover,
.gear[data-open="yes"] {
  color: var(--accent);
  background: var(--accent-dim);
}
.gear-plan {
  color: var(--info);
}
.settings {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.settings label {
  font-size: var(--text-sm);
  color: var(--muted);
  margin-top: var(--sp-2);
}
.settings select {
  width: 100%;
}
.settings .check {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--ink-2);
  margin-top: var(--sp-3);
  font-size: var(--text-md);
}
.idem-note {
  margin: 0;
  line-height: var(--lh-tight);
}
.hint {
  color: var(--faint);
  font-size: var(--text-xs);
  white-space: nowrap;
}
.send {
  flex: none;
  padding: 9px 16px;
  border-radius: var(--r-3);
}
.send:disabled {
  background: var(--surface-2);
  border-color: var(--line);
  color: var(--faint);
}
.stop {
  flex: none;
  padding: 9px 16px;
  border-radius: var(--r-3);
  background: transparent;
  border-color: rgba(224, 93, 93, 0.45);
  color: var(--bad);
}
.stop:hover {
  background: rgba(224, 93, 93, 0.12);
  border-color: var(--bad);
}
@media (max-width: 720px) {
  .composer {
    padding: 8px 12px 10px;
  }
  .hint {
    display: none;
  }
}
</style>
