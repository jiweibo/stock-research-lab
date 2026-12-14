import { useMemo } from "react";
import ReactEChartsCore from "echarts-for-react/lib/core";
import * as echarts from "echarts/core";
import { LineChart } from "echarts/charts";
import { GridComponent, LegendComponent, TooltipComponent } from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";

echarts.use([LineChart, GridComponent, LegendComponent, TooltipComponent, CanvasRenderer]);

export type HoldoutResults = Record<string, { nav?: Array<{ day: string; nav: string | number }> }>;

export default function HoldoutChart({ results }: { results: HoldoutResults }) {
  const chartOption = useMemo(() => {
    const benchmark = results.benchmark?.nav ?? [];
    const dates = benchmark.map((point) => point.day);
    const series = Object.entries(results).map(([id, item]) => {
      const nav = item.nav ?? [];
      const base = Number(nav[0]?.nav ?? 1);
      return {
        name: id === "benchmark" ? "固定权重基准" : id,
        type: "line",
        smooth: false,
        symbol: "circle",
        symbolSize: 5,
        showSymbol: nav.length < 20,
        lineStyle: { width: id === "benchmark" ? 2 : 2.5, type: id === "benchmark" ? "dashed" : "solid" },
        data: nav.map((point) => (Number(point.nav) / base - 1) * 100),
      };
    });
    return {
      // Keep the existing series colors on the dark console after the ECharts 6 upgrade.
      color: ["#5470c6", "#91cc75", "#fac858", "#ee6666", "#73c0de", "#3ba272", "#fc8452", "#9a60b4", "#ea7ccc"],
      tooltip: { trigger: "axis", valueFormatter: (value: number) => value.toFixed(2) + "%" },
      legend: { top: 4, textStyle: { color: "#a8b5c8" } },
      grid: { left: 54, right: 22, top: 42, bottom: 34 },
      xAxis: { type: "category", data: dates, boundaryGap: false, axisLabel: { color: "#8291a8" }, axisLine: { lineStyle: { color: "#29364a" } } },
      yAxis: { type: "value", axisLabel: { color: "#8291a8", formatter: "{value}%" }, splitLine: { lineStyle: { color: "#202d40" } } },
      series,
    };
  }, [results]);

  return <ReactEChartsCore echarts={echarts} option={chartOption} style={{ height: 300, width: "100%" }} notMerge />;
}
