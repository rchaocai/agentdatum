<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";

import { ApiError, fetchReady } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import Icon from "@/ui/Icon.vue";
import Popover from "@/ui/Popover.vue";
import StatusDot from "@/ui/StatusDot.vue";

const auth = useAuthStore();
// A refusal with a reason is a hint, not a dead end: "请求缺少凭据"
// alone does not tell the operator what to type.
const why = ref("");
const settingsOpen = ref(false);
// /readyz reports whether the assembly behind this console is truly
// serving (profiles loaded, state backend writable) — distinct from
// whether *our* credential was accepted.
const service = ref<"ok" | "bad" | "unknown">("unknown");
let pollTimer: ReturnType<typeof setInterval> | undefined;

async function checkService(): Promise<void> {
  try {
    service.value = (await fetchReady()) ? "ok" : "bad";
  } catch {
    service.value = "bad";
  }
}

function startPolling(): void {
  void checkService();
  pollTimer = setInterval(() => {
    if (document.hidden) return;
    void checkService();
  }, 30000);
}

onMounted(startPolling);
onBeforeUnmount(() => clearInterval(pollTimer));

const summary = computed(() => {
  if (auth.connected !== "ok") return null;
  return {
    profiles: auth.meta?.profiles.length ?? 0,
    metrics: auth.meta?.metrics.length ?? 0,
    skills: auth.meta?.skills?.length ?? 0,
  };
});

const skillTitle = computed(() => {
  const skills = auth.meta?.skills ?? [];
  if (!skills.length) return "";
  return (
    "模型可按名加载的技能：\n" +
    skills
      .map((s) => `${s.name}（${s.mode === "fork" ? "子代理执行" : "主线执行"}）：${s.description}`)
      .join("\n")
  );
});

async function ping(): Promise<void> {
  auth.connected = "unknown";
  why.value = "";
  try {
    const { fetchMeta } = await import("@/api/client");
    auth.meta = await fetchMeta(auth.credential);
    auth.connected = "ok";
    auth.persist();
    void checkService();
  } catch (error) {
    auth.connected = "failed";
    auth.meta = null;
    if (error instanceof ApiError && error.kind === "no_credentials") {
      why.value = "请先填写 API key（本地演示服务是 dev-key）或 Bearer token";
    } else {
      why.value = error instanceof Error ? error.message : String(error);
    }
  }
}
</script>

<template>
  <div class="auth">
    <span
      class="svc"
      :title="service === 'ok' ? '服务就绪' : service === 'bad' ? '服务未就绪' : '服务状态未知'"
    >
      <StatusDot :state="service" />
    </span>
    <Popover v-model:open="settingsOpen" align="right" :width="320">
      <template #trigger="{ open, toggle }">
        <button
          class="conn"
          type="button"
          :data-open="open ? 'yes' : 'no'"
          :data-state="auth.connected"
          :title="skillTitle"
          @click="toggle"
        >
          <Icon name="gear" :size="13" />
          <span v-if="auth.connected === 'ok'">已连接</span>
          <span v-else>未连接</span>
        </button>
      </template>
      <div class="form">
        <label>API key（开发模式）</label>
        <input
          v-model="auth.apiKey"
          type="password"
          placeholder="dev-key"
          @keyup.enter="ping"
        />
        <label>Bearer token（生产 OIDC）</label>
        <input
          v-model="auth.bearer"
          type="password"
          @keyup.enter="ping"
        />
        <button class="primary connect" type="button" @click="ping">连通</button>
        <p v-if="why" class="bad reason">{{ why }}</p>
        <p v-else-if="summary" class="muted reason">
          形态 {{ summary.profiles }} · 指标 {{ summary.metrics }} · 技能
          {{ summary.skills }}
        </p>
      </div>
    </Popover>
  </div>
</template>

<style scoped>
.auth {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: var(--sp-3);
}
.svc {
  display: inline-flex;
  align-items: center;
}
.conn {
  font-size: var(--text-sm);
  padding: 4px 10px;
}
.conn[data-state="ok"] {
  color: var(--ok);
  border-color: rgba(70, 181, 127, 0.35);
}
.conn[data-state="failed"] {
  color: var(--bad);
  border-color: rgba(224, 93, 93, 0.35);
}
.conn[data-open="yes"] {
  border-color: var(--accent);
  color: var(--accent);
}
.form {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.form label {
  font-size: var(--text-sm);
  color: var(--muted);
  margin-top: var(--sp-1);
}
.connect {
  margin-top: var(--sp-2);
  justify-content: center;
}
.reason {
  margin: var(--sp-2) 0 0;
  line-height: var(--lh-tight);
}
</style>
