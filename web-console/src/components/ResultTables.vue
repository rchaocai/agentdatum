<script setup lang="ts">
import SheetChart from "@/components/SheetChart.vue";
import type { ResultTable } from "@/api/types";

defineProps<{ tables: ResultTable[] }>();
</script>

<template>
  <div v-if="tables.length === 0" class="muted">（无结果表）</div>
  <section v-for="(sheet, index) in tables" :key="index" class="sheet">
    <h4>
      {{ sheet.sql.slice(0, 90) }}
      <span v-if="sheet.truncated" class="muted">truncated</span>
    </h4>
    <table>
      <thead>
        <tr>
          <th v-for="column in sheet.columns" :key="column">{{ column }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(row, r) in sheet.rows" :key="r">
          <td v-for="(cell, c) in row" :key="c">{{ cell }}</td>
        </tr>
      </tbody>
    </table>
    <SheetChart :sheet="sheet" />
  </section>
</template>

<style scoped>
.sheet {
  margin-bottom: 16px;
}
h4 {
  font-size: 12.5px;
  color: var(--muted);
  word-break: break-all;
}
table {
  border-collapse: collapse;
  font-size: 12.5px;
  font-family: ui-monospace, Menlo, monospace;
}
th,
td {
  border: 1px solid var(--line);
  padding: 3px 9px;
  text-align: right;
}
th {
  background: var(--wash);
}
th:first-child,
td:first-child {
  text-align: left;
}
</style>
