<script setup lang="ts">
import { ref } from "vue";

import { ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
// A refusal with a reason is a hint, not a dead end: "请求缺少凭据"
// alone does not tell the operator what to type.
const why = ref("");

async function ping(): Promise<void> {
  auth.connected = "unknown";
  why.value = "";
  try {
    const { fetchMeta } = await import("@/api/client");
    auth.meta = await fetchMeta(auth.credential);
    auth.connected = "ok";
    auth.persist();
  } catch (error) {
    auth.connected = "failed";
    auth.meta = null;
    if (error instanceof ApiError && error.kind === "no_credentials") {
      why.value = "先在左边输入 API key（本地演示服务是 dev-key）或 Bearer token";
    } else {
      why.value = error instanceof Error ? error.message : String(error);
    }
  }
}
</script>

<template>
  <div class="auth">
    <input
      v-model="auth.apiKey"
      type="password"
      placeholder="API key（开发模式）"
      @keyup.enter="ping"
    />
    <input
      v-model="auth.bearer"
      type="password"
      placeholder="Bearer token（生产 OIDC）"
      @keyup.enter="ping"
    />
    <button @click="ping">连通</button>
    <span class="state" :data-state="auth.connected">
      <template v-if="auth.connected === 'ok'">
        ok · 形态 {{ auth.meta?.profiles.length ?? 0 }} · 指标
        {{ auth.meta?.metrics.length ?? 0 }}
      </template>
      <template v-else-if="auth.connected === 'failed'">连接失败{{ why ? ` — ${why}` : "" }}</template>
      <template v-else>未连接</template>
    </span>
  </div>
</template>

<style scoped>
.auth {
  display: flex;
  align-items: center;
  gap: 8px;
}
.state[data-state="ok"] {
  color: var(--ok);
}
.state[data-state="failed"] {
  color: var(--bad);
}
.state {
  max-width: 480px;
}
</style>
