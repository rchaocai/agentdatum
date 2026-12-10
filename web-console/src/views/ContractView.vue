<script setup lang="ts">
import { ref } from "vue";

import { api, ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import CopyButton from "@/ui/CopyButton.vue";
import StatusDot from "@/ui/StatusDot.vue";
import Workbench from "@/components/mechanism/Workbench.vue";

const auth = useAuthStore();
const sql = ref(
  "SELECT customers.city, count(orders.order_id) FROM orders " +
    "JOIN customers ON orders.cust_id = customers.cust_id GROUP BY customers.city",
);
const report = ref("");
const duckRows = ref<string[][]>([]);
const sqliteRows = ref<string[][]>([]);
const verdict = ref("");
const verdictState = ref<"ok" | "bad" | "unknown">("unknown");
const busy = ref(false);
const error = ref("");

interface ContractResponse {
  render: string;
  truth: { equal: boolean | null; duckdb_rows: string[][]; sqlite_rows: string[][]; error: string };
}

async function run(): Promise<void> {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  verdict.value = "";
  try {
    const body = await api<ContractResponse>("/api/contract", auth.credential, {
      sql: sql.value,
    });
    report.value = body.render;
    duckRows.value = body.truth.duckdb_rows;
    sqliteRows.value = body.truth.sqlite_rows;
    if (body.truth.error) {
      verdict.value = `第二引擎拒绝：${body.truth.error}`;
      verdictState.value = "bad";
    } else {
      verdict.value = body.truth.equal ? "行多重集相等" : "不等";
      verdictState.value = body.truth.equal ? "ok" : "bad";
    }
  } catch (exc) {
    error.value = exc instanceof ApiError ? exc.message : String(exc);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <Workbench
    title="契约与真值"
    hint="输出契约三关 + 双引擎行多重集比对"
    :busy="busy"
    :error="error"
  >
    <div class="field-row">
      <label class="field-grow">
        SQL
        <textarea v-model="sql" rows="4" class="mono"></textarea>
      </label>
    </div>
    <button class="primary" :disabled="busy" @click="run">三关 + 双引擎</button>
    <template #outputs>
      <section v-if="report">
        <div class="panel-head">
          <h3>三关</h3>
          <CopyButton :text="report" label="复制三关报告" />
        </div>
        <pre class="out">{{ report }}</pre>
      </section>
      <div v-if="verdict" class="grid-2">
        <section>
          <h3>DuckDB 行</h3>
          <div class="table-scroll">
            <table>
              <tbody>
                <tr v-for="(row, r) in duckRows" :key="r">
                  <td v-for="(cell, c) in row" :key="c">{{ cell }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
        <section>
          <h3 class="verdict-head">
            SQLite 行
            <span class="verdict" :data-state="verdictState">
              <StatusDot :state="verdictState" />
              {{ verdict }}
            </span>
          </h3>
          <div class="table-scroll">
            <table>
              <tbody>
                <tr v-for="(row, r) in sqliteRows" :key="r">
                  <td v-for="(cell, c) in row" :key="c">{{ cell }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </template>
  </Workbench>
</template>

<style scoped>
button.primary {
  margin-bottom: 12px;
}
.verdict-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.verdict {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--text-sm);
  font-weight: 400;
}
.verdict[data-state="ok"] {
  color: var(--ok);
}
.verdict[data-state="bad"] {
  color: var(--bad);
}
.table-scroll {
  overflow-x: auto;
  border: 1px solid var(--line);
  border-radius: var(--r-2);
}
table {
  border-collapse: collapse;
  font-size: var(--text-sm);
  font-family: var(--font-mono);
}
td {
  border-bottom: 1px solid var(--line);
  padding: 4px 12px;
  text-align: right;
  font-variant-numeric: tabular-nums;
  color: var(--ink-2);
  white-space: nowrap;
}
td:first-child {
  text-align: left;
}
tr:last-child td {
  border-bottom: none;
}
</style>
