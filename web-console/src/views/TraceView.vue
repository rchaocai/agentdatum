<script setup lang="ts">
import { ref } from "vue";

import { api, ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";

const auth = useAuthStore();
const chat = useChatStore();
const traceId = ref("");
const overview = ref("");
const lineage = ref("");
const counts = ref("");
const error = ref("");

interface ReplayResponse {
  render: string;
  lineage: string;
  events: number;
  spans: number;
}

async function replay(): Promise<void> {
  error.value = "";
  const id = traceId.value.trim() || chat.sessionId || "";
  if (!id) {
    error.value = "先在对话页跑一个问题，或填一个会话 id";
    return;
  }
  try {
    const body = await api<ReplayResponse>(
      `/api/replay?session=${encodeURIComponent(id)}`,
      auth.credential,
    );
    overview.value = body.render;
    lineage.value = body.lineage;
    counts.value = `${body.events} events / ${body.spans} spans`;
  } catch (exc) {
    error.value = exc instanceof ApiError ? exc.message : String(exc);
  }
}
</script>

<template>
  <div class="row">
    <label class="grow">
      会话 id
      <input v-model="traceId" :placeholder="chat.sessionId ?? '例如 1a2b3c4d5e6f'" />
    </label>
    <button @click="replay">回放</button>
  </div>
  <p v-if="error" class="bad">{{ error }}</p>
  <p v-if="counts" class="muted">{{ counts }} · 派生自同一份事件日志，在线等于离线</p>
  <div class="two-col">
    <section>
      <h3>概览</h3>
      <pre class="out">{{ overview || "（未回放）" }}</pre>
    </section>
    <section>
      <h3>血缘</h3>
      <pre class="out">{{ lineage || "（未回放）" }}</pre>
    </section>
  </div>
</template>

<style scoped>
.row {
  display: flex;
  gap: 12px;
  align-items: end;
  margin-bottom: 10px;
}
.grow {
  flex: 1;
}
label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
}
.two-col {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 18px;
}
</style>
