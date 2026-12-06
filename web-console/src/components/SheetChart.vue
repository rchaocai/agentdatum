<script setup lang="ts">
import * as echarts from "echarts";
import { onBeforeUnmount, onMounted, ref, watch } from "vue";

import type { ResultTable } from "@/api/types";

// The report half of the console: one bar chart per result sheet, over
// the first numeric column with the first text column as the category
// axis. Sheets without that shape are skipped rather than coerced — a
// chart that invents an axis is a chart that lies.
const props = defineProps<{ sheet: ResultTable }>();
const host = ref<HTMLDivElement | null>(null);
let chart: echarts.ECharts | null = null;

function series(sheet: ResultTable): { labels: string[]; values: number[] } | null {
  const numeric = sheet.columns.findIndex((_, index) =>
    sheet.rows.some((row) => row[index] !== "" && !Number.isNaN(Number(row[index]))),
  );
  if (numeric < 0) return null;
  const labelColumn = sheet.columns.findIndex(
    (_, index) => index !== numeric && sheet.rows.some((row) => row[index] !== ""),
  );
  return {
    labels: sheet.rows.map((row) =>
      labelColumn >= 0 ? String(row[labelColumn]) : String(row[0] ?? ""),
    ),
    values: sheet.rows.map((row) => Number(row[numeric])),
  };
}

function render(): void {
  if (!host.value) return;
  const data = series(props.sheet);
  if (!data) {
    host.value.style.display = "none";
    return;
  }
  host.value.style.display = "";
  chart ??= echarts.init(host.value);
  chart.setOption({
    grid: { left: 60, right: 16, top: 16, bottom: 40 },
    tooltip: { trigger: "axis" },
    xAxis: { type: "category", data: data.labels },
    yAxis: { type: "value" },
    series: [{ type: "bar", data: data.values, barMaxWidth: 42 }],
  });
}

onMounted(render);
watch(() => props.sheet, render, { deep: true });
onBeforeUnmount(() => {
  chart?.dispose();
  chart = null;
});
</script>

<template>
  <div ref="host" class="chart"></div>
</template>

<style scoped>
.chart {
  width: 100%;
  height: 220px;
  margin-top: 8px;
}
</style>
