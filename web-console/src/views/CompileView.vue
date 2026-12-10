<script setup lang="ts">
import { computed, ref } from "vue";

import { api, ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import CopyButton from "@/ui/CopyButton.vue";
import Workbench from "@/components/mechanism/Workbench.vue";

const auth = useAuthStore();
const metric = ref("贷款笔数");
const dimensions = ref("district.A3");
const filters = ref("");
const planText = ref("");
const sqlText = ref("");
const dialects = ref<string[]>([]);
const busy = ref(false);
const error = ref("");

// 契约登记的全部指标做成可选下拉；当前值不在列表里时（如本地契约
// 与服务端契约不同）保留它，避免选中值凭空消失。
const metricOptions = computed(() => {
  const names = auth.meta?.metrics ?? [];
  return names.includes(metric.value) || !metric.value
    ? names
    : [...names, metric.value];
});

interface CompileResponse {
  plan_text: string;
  path: string[];
  canonical: string;
  dialects: Record<string, string>;
  plan: Record<string, unknown>;
}

async function compile(): Promise<void> {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  planText.value = "";
  sqlText.value = "";
  const payload: Record<string, unknown> = { metrics: [metric.value.trim()] };
  const dims = dimensions.value.split(",").map((s) => s.trim()).filter(Boolean);
  const flts = filters.value.split(",").map((s) => s.trim()).filter(Boolean);
  if (dims.length) payload.dimensions = dims;
  if (flts.length) payload.filters = flts;
  try {
    const response = await api<CompileResponse>(
      "/api/compile",
      auth.credential,
      payload,
    );
    planText.value = response.plan_text;
    dialects.value = Object.keys(response.dialects);
    sqlText.value =
      response.canonical +
      "\n\n" +
      Object.entries(response.dialects)
        .map(([name, sql]) => `-- ${name}\n${sql}`)
        .join("\n\n");
  } catch (exc) {
    error.value = exc instanceof ApiError ? exc.message : String(exc);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <Workbench
    title="语义编译"
    hint="把指标 / 维度 / 过滤编译为逻辑计划与规范 SQL"
    :busy="busy"
    :error="error"
  >
    <div class="field-row">
      <label class="field-grow">
        指标
        <select v-model="metric">
          <option v-for="name in metricOptions" :key="name" :value="name">
            {{ name }}
          </option>
        </select>
      </label>
      <label class="field-grow">
        维度（逗号分隔，模型.列）
        <input v-model="dimensions" />
      </label>
      <label class="field-grow">
        过滤（逗号分隔）
        <input v-model="filters" placeholder="loan.status IN ('C','D')" />
      </label>
      <button class="primary" :disabled="busy" @click="compile">编译</button>
    </div>
    <template #outputs>
      <p v-if="dialects.length && !error" class="muted dialects">
        方言：{{ dialects.join("、") }}
      </p>
      <div class="grid-2">
        <section>
          <div class="panel-head">
            <h3>逻辑计划</h3>
            <CopyButton v-if="planText" :text="planText" label="复制逻辑计划" />
          </div>
          <pre class="out">{{ planText || "（未编译）" }}</pre>
        </section>
        <section>
          <div class="panel-head">
            <h3>规范 SQL 与方言</h3>
            <CopyButton v-if="sqlText" :text="sqlText" label="复制 SQL" />
          </div>
          <pre class="out">{{ sqlText || "（未编译）" }}</pre>
        </section>
      </div>
    </template>
  </Workbench>
</template>

<style scoped>
.dialects {
  margin: 0 0 10px;
}
</style>
