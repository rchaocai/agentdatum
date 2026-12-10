/* ECharts dark theme for the control room. Registered once at module
   import (registerTheme is idempotent); SheetChart is the only
   consumer, so echarts stays in the chat chunk. */

import * as echarts from "echarts";

const INK_2 = "#aab0ba";
const LINE = "rgba(235,238,245,0.16)";
const SPLIT = "rgba(235,238,245,0.06)";
const SURFACE_3 = "#272d37";
const SANS =
  '-apple-system, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif';

echarts.registerTheme("agentdatum", {
  backgroundColor: "transparent",
  color: ["#f2a33c", "#7ba3c9", "#46b57f", "#e3c35c", "#e05d5d", "#b58ce0"],
  textStyle: { color: INK_2, fontFamily: SANS },
  legend: { textStyle: { color: INK_2 } },
  tooltip: {
    backgroundColor: SURFACE_3,
    borderColor: LINE,
    textStyle: { color: "#e6e4dd", fontSize: 12 },
    extraCssText: "box-shadow: 0 8px 32px rgba(0,0,0,0.5);",
  },
  categoryAxis: {
    axisLine: { lineStyle: { color: LINE } },
    axisTick: { lineStyle: { color: LINE } },
    axisLabel: { color: INK_2 },
    splitLine: { show: false },
  },
  valueAxis: {
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: { color: INK_2 },
    splitLine: { lineStyle: { color: SPLIT } },
  },
});

export const CHART_BASE = {
  grid: { left: 8, right: 12, top: 16, bottom: 8, containLabel: true },
  tooltip: {
    trigger: "axis",
    axisPointer: {
      type: "shadow",
      shadowStyle: { color: "rgba(235,238,245,0.06)" },
    },
  },
} as const;
