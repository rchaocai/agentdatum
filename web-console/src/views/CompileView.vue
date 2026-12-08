<script setup lang="ts">
import { computed, ref } from "vue";

import { api, ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
const metric = ref("贷款笔数");
const dimensions = ref("district.A3");
const filters = ref("");
const planText = ref("");
const sqlText = ref("");
const dialects = ref<string[]>([]);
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
  }
}
</script>

<template>
  <div class="row">
    <label class="grow">
      指标
      <select v-model="metric">
        <option v-for="name in metricOptions" :key="name" :value="name">
          {{ name }}
        </option>
      </select>
    </label>
    <label class="grow">
      维度（逗号分隔，模型.列）
      <input v-model="dimensions" />
    </label>
    <label class="grow">
      过滤（逗号分隔）
      <input v-model="filters" placeholder="loan.status IN ('C','D')" />
    </label>
    <button @click="compile">编译</button>
  </div>
  <p v-if="error" class="bad">{{ error }}</p>
  <p v-else-if="dialects.length" class="muted">
    方言：{{ dialects.join("、") }}
  </p>
  <div class="two-col">
    <section>
      <h3>逻辑计划</h3>
      <pre class="out">{{ planText || "（未编译）" }}</pre>
    </section>
    <section>
      <h3>规范 SQL 与方言</h3>
      <pre class="out">{{ sqlText || "（未编译）" }}</pre>
    </section>
  </div>
</template>

<style scoped>
.row {
  display: flex;
  gap: 12px;
  align-items: end;
  flex-wrap: wrap;
  margin-bottom: 12px;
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
