<script setup lang="ts">
import { ref } from "vue";

import { api, ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";
import CopyButton from "@/ui/CopyButton.vue";
import Icon from "@/ui/Icon.vue";
import Workbench from "@/components/mechanism/Workbench.vue";

const auth = useAuthStore();
const chat = useChatStore();
const traceId = ref("");
const overview = ref("");
const lineage = ref("");
const counts = ref("");
const busy = ref(false);
const error = ref("");

interface ReplayResponse {
  render: string;
  lineage: string;
  events: number;
  spans: number;
}

async function replay(): Promise<void> {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  const id = traceId.value.trim() || chat.sessionId || "";
  if (!id) {
    error.value = "先在对话页跑一个问题，或填一个会话 id";
    busy.value = false;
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
  } finally {
    busy.value = false;
  }
}

function useCurrentSession(): void {
  if (chat.sessionId) traceId.value = chat.sessionId;
}
</script>

<template>
  <Workbench
    title="Trace 回放"
    hint="从事件日志派生 span 与血缘，在线等于离线"
    :busy="busy"
    :error="error"
  >
    <div class="field-row">
      <label class="field-grow">
        会话 id
        <input v-model="traceId" :placeholder="chat.sessionId ?? '例如 1a2b3c4d5e6f'" class="mono" />
      </label>
      <button
        class="secondary"
        type="button"
        :disabled="!chat.sessionId"
        :title="chat.sessionId ? '填入当前对话页的会话 id' : '对话页还没有会话'"
        @click="useCurrentSession"
      >
        <Icon name="plus" :size="13" /> 使用当前会话
      </button>
      <button class="primary" :disabled="busy" @click="replay">回放</button>
    </div>
    <template #outputs>
      <p v-if="counts" class="muted counts mono">
        {{ counts }} · 派生自同一份事件日志，在线等于离线
      </p>
      <div class="grid-2">
        <section>
          <div class="panel-head">
            <h3>概览</h3>
            <CopyButton v-if="overview" :text="overview" label="复制概览" />
          </div>
          <pre class="out">{{ overview || "（未回放）" }}</pre>
        </section>
        <section>
          <div class="panel-head">
            <h3>血缘</h3>
            <CopyButton v-if="lineage" :text="lineage" label="复制血缘" />
          </div>
          <pre class="out">{{ lineage || "（未回放）" }}</pre>
        </section>
      </div>
    </template>
  </Workbench>
</template>

<style scoped>
.counts {
  margin: 0 0 10px;
}
</style>
