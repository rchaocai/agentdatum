<script setup lang="ts">
import SheetChart from "@/components/SheetChart.vue";
import CopyButton from "@/ui/CopyButton.vue";
import type { ResultTable } from "@/api/types";

defineProps<{ tables: ResultTable[] }>();

// Numeric-looking columns right-align; text columns stay left. A
// text cell shoved to the right edge reads like a broken ledger.
function numeric(sheet: ResultTable, index: number): boolean {
  return sheet.rows.some(
    (row) => row[index] !== "" && !Number.isNaN(Number(row[index])),
  );
}
</script>

<template>
  <div v-if="tables.length === 0" class="muted">（无结果表）</div>
  <section v-for="(sheet, index) in tables" :key="index" class="sheet">
    <header class="sheet-head">
      <h4 :title="sheet.sql">{{ sheet.sql.slice(0, 90) }}</h4>
      <span v-if="sheet.truncated" class="badge" title="服务端截断了行数，表格不是全量结果">已截断</span>
      <CopyButton :text="sheet.sql" label="复制 SQL" />
    </header>
    <div class="table-scroll">
      <table>
        <thead>
          <tr>
            <th v-for="column in sheet.columns" :key="column">{{ column }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(row, r) in sheet.rows" :key="r">
            <td
              v-for="(cell, c) in row"
              :key="c"
              :data-align="numeric(sheet, c) && c > 0 ? 'right' : 'left'"
            >
              {{ cell }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <SheetChart :sheet="sheet" />
  </section>
</template>

<style scoped>
.sheet {
  margin-bottom: 18px;
}
.sheet-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
h4 {
  font-size: var(--text-xs);
  color: var(--muted);
  font-family: var(--font-mono);
  font-weight: 400;
  word-break: break-all;
  margin: 0;
  flex: 1;
  min-width: 0;
}
.badge {
  flex: none;
  font-size: var(--text-xs);
  color: var(--warn);
  background: rgba(227, 195, 92, 0.12);
  border: 1px solid rgba(227, 195, 92, 0.3);
  border-radius: var(--r-pill);
  padding: 1px 8px;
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
  min-width: 40%;
}
th,
td {
  padding: 4px 12px;
  text-align: left;
  white-space: nowrap;
}
th {
  background: var(--surface-2);
  color: var(--ink-2);
  font-weight: 500;
  border-bottom: 1px solid var(--line-strong);
}
td {
  border-bottom: 1px solid var(--line);
  color: var(--ink-2);
}
tbody tr:last-child td {
  border-bottom: none;
}
tbody tr:hover td {
  background: var(--surface-2);
}
td[data-align="right"] {
  text-align: right;
  font-variant-numeric: tabular-nums;
}
</style>
