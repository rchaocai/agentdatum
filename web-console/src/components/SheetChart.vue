<script setup lang="ts">
import * as echarts from "echarts";
import { onBeforeUnmount, onMounted, ref, watch } from "vue";

import type { ResultTable } from "@/api/types";
import { CHART_BASE } from "@/ui/chartTheme";

// The report half of the console: one bar chart per result sheet, over
// the first numeric column with the first text column as the category
// axis. Sheets without that shape are skipped rather than coerced — a
// chart that invents an axis is a chart that lies — but the skip is
// said out loud instead of vanishing silently.
const props = defineProps<{ sheet: ResultTable }>();
const host = ref<HTMLDivElement | null>(null);
const skipped = ref(false);
let chart: echarts.ECharts | null = null;
let observer: ResizeObserver | null = null;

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
    skipped.value = true;
    return;
  }
  skipped.value = false;
  chart ??= echarts.init(host.value, "agentdatum");
  chart.setOption({
    ...CHART_BASE,
    xAxis: { type: "category", data: data.labels },
    yAxis: { type: "value" },
    series: [{ type: "bar", data: data.values, barMaxWidth: 42 }],
  });
}

onMounted(() => {
  render();
  observer = new ResizeObserver(() => chart?.resize());
  if (host.value) observer.observe(host.value);
});
watch(() => props.sheet, render, { deep: true });
onBeforeUnmount(() => {
  observer?.disconnect();
  observer = null;
  chart?.dispose();
  chart = null;
});
</script>

<template>
  <p v-if="skipped" class="muted skip-note">该结果表没有可绘制的数值列，跳过图表。</p>
  <div v-show="!skipped" ref="host" class="chart"></div>
</template>

<style scoped>
.chart {
  width: 100%;
  height: 220px;
  margin-top: 10px;
}
.skip-note {
  margin: 8px 0 0;
  font-size: var(--text-xs);
}
</style>
