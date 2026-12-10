<script setup lang="ts">
import { ref } from "vue";

import { api, ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import { DRY_STATE_LABELS } from "@/ui/labels";
import CopyButton from "@/ui/CopyButton.vue";
import Workbench from "@/components/mechanism/Workbench.vue";

const auth = useAuthStore();
const sql = ref(
  "SELECT orders.pay_channel, count(orders.order_id) FROM orders GROUP BY orders.pay_channel",
);
const checks = ref<{ name: string; state: string; detail: string }[]>([]);
const diagnoses = ref("");
const busy = ref(false);
const error = ref("");

interface DryResponse {
  render: string;
  report: { checks: { name: string; state: string; detail: string }[]; diagnoses: { message?: string }[] };
}

async function run(): Promise<void> {
  if (busy.value) return;
  busy.value = true;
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
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <Workbench
    title="Dry-Plan 五检"
    hint="发引擎前对 SQL 做五项离线检查"
    :busy="busy"
    :error="error"
  >
    <div class="field-row">
      <label class="field-grow">
        SQL
        <textarea v-model="sql" rows="4" class="mono"></textarea>
      </label>
    </div>
    <button class="primary" :disabled="busy" @click="run">五检</button>
    <template #outputs>
      <section v-if="checks.length">
        <div class="panel-head">
          <h3>检查</h3>
        </div>
        <div v-for="check in checks" :key="check.name" class="check">
          <code class="mono">{{ check.name }}</code>
          <span
            class="state"
            :data-status="check.state"
            :title="check.state"
          >{{ DRY_STATE_LABELS[check.state] ?? check.state }}</span>
          <span class="muted">{{ check.detail }}</span>
        </div>
      </section>
      <section v-if="diagnoses">
        <div class="panel-head">
          <h3>诊断</h3>
          <CopyButton v-if="diagnoses" :text="diagnoses" label="复制诊断" />
        </div>
        <pre class="out">{{ diagnoses }}</pre>
      </section>
    </template>
  </Workbench>
</template>

<style scoped>
button.primary {
  margin-bottom: 12px;
}
.check {
  display: flex;
  gap: 12px;
  padding: 4px 0;
  font-size: var(--text-md);
  align-items: baseline;
  border-bottom: 1px solid var(--line);
}
.check:last-child {
  border-bottom: none;
}
.state {
  font-size: var(--text-sm);
  flex: none;
}
.state[data-status="passed"] {
  color: var(--ok);
}
.state[data-status="failed"] {
  color: var(--bad);
}
.state[data-status="not_applicable"] {
  color: var(--muted);
}
</style>
