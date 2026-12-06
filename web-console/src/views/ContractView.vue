<script setup lang="ts">
import { ref } from "vue";

import { api, ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
const sql = ref(
  "SELECT customers.city, count(orders.order_id) FROM orders " +
    "JOIN customers ON orders.cust_id = customers.cust_id GROUP BY customers.city",
);
const report = ref("");
const duckRows = ref<string[][]>([]);
const sqliteRows = ref<string[][]>([]);
const verdict = ref("");
const error = ref("");

interface ContractResponse {
  render: string;
  truth: { equal: boolean | null; duckdb_rows: string[][]; sqlite_rows: string[][]; error: string };
}

async function run(): Promise<void> {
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
    } else {
      verdict.value = body.truth.equal ? "行多重集相等" : "不等";
    }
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
  <button @click="run">三关 + 双引擎</button>
  <p v-if="error" class="bad">{{ error }}</p>
  <section v-if="report">
    <h3>三关</h3>
    <pre class="out">{{ report }}</pre>
  </section>
  <div class="two-col" v-if="verdict">
    <section>
      <h3>DuckDB 行</h3>
      <table>
        <tbody>
          <tr v-for="(row, r) in duckRows" :key="r">
            <td v-for="(cell, c) in row" :key="c">{{ cell }}</td>
          </tr>
        </tbody>
      </table>
    </section>
    <section>
      <h3>SQLite 行 · {{ verdict }}</h3>
      <table>
        <tbody>
          <tr v-for="(row, r) in sqliteRows" :key="r">
            <td v-for="(cell, c) in row" :key="c">{{ cell }}</td>
          </tr>
        </tbody>
      </table>
    </section>
  </div>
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
.two-col {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 18px;
}
table {
  border-collapse: collapse;
  font-size: 12.5px;
  font-family: ui-monospace, Menlo, monospace;
}
td {
  border: 1px solid var(--line);
  padding: 3px 9px;
  text-align: right;
}
td:first-child {
  text-align: left;
}
</style>
