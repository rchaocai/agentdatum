<script setup lang="ts">
import { ref } from "vue";

import { api, ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
const sql = ref(
  "SELECT orders.pay_channel, count(orders.order_id) FROM orders GROUP BY orders.pay_channel",
);
const checks = ref<{ name: string; state: string; detail: string }[]>([]);
const diagnoses = ref("");
const error = ref("");

interface DryResponse {
  render: string;
  report: { checks: { name: string; state: string; detail: string }[]; diagnoses: { message?: string }[] };
}

async function run(): Promise<void> {
  error.value = "";
  try {
    const body = await api<DryResponse>("/api/dryplan", auth.credential, {
      sql: sql.value,
    });
    checks.value = body.report.checks;
    diagnoses.value =
      body.report.diagnoses.map((d) => d.message ?? JSON.stringify(d)).join("\n") ||
      "（无诊断）";
  } catch (exc) {
    error.value = exc instanceof ApiError ? exc.message : String(exc);
  }
}
</script>

<template>
  <div class="row">
    <label class="grow">
      SQL
      <textarea v-model="sql" rows="4"></textarea>
    </label>
  </div>
  <button @click="run">五检</button>
  <p v-if="error" class="bad">{{ error }}</p>
  <section v-if="checks.length">
    <h3>检查</h3>
    <div v-for="check in checks" :key="check.name" class="check">
      <code>{{ check.name }}</code>
      <span :class="`state-${check.state}`">{{ check.state }}</span>
      <span class="muted">{{ check.detail }}</span>
    </div>
  </section>
  <section v-if="diagnoses">
    <h3>诊断</h3>
    <pre class="out">{{ diagnoses }}</pre>
  </section>
</template>

<style scoped>
.row {
  display: flex;
  gap: 12px;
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
textarea {
  font-family: ui-monospace, Menlo, monospace;
}
.check {
  display: flex;
  gap: 12px;
  padding: 2px 0;
  font-size: 13px;
}
.state-passed {
  color: var(--ok);
}
.state-failed {
  color: var(--bad);
}
.state-not_applicable {
  color: var(--muted);
}
</style>
