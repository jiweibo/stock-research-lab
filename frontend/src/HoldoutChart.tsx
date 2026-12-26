import { useLayoutEffect, useRef, useState } from "react";
import {
  CategoryScale, Chart, Legend, LinearScale, LineController, LineElement, PointElement, Tooltip,
} from "chart.js";

Chart.register(LineController, LineElement, PointElement, CategoryScale, LinearScale, Legend, Tooltip);

const colors = ["#5470c6", "#91cc75", "#fac858", "#ee6666", "#73c0de", "#3ba272", "#fc8452", "#9a60b4", "#ea7ccc"];

export type HoldoutResults = Record<string, { nav?: Array<{ day: string; nav: string | number }> }>;

function drawChart(canvas: HTMLCanvasElement, results: HoldoutResults) {
  const datasets = Object.entries(results).map(([id, item], index) => {
    const nav = item.nav ?? [];
    const base = Number(nav[0]?.nav ?? 1);
    const color = colors[index % colors.length];
    return {
      label: id === "benchmark" ? "固定权重基准" : id,
      borderColor: color,
      backgroundColor: color,
      borderDash: id === "benchmark" ? [6, 4] : [],
      borderWidth: id === "benchmark" ? 2 : 2.5,
      pointRadius: nav.length < 20 ? 2.5 : 0,
      data: nav.map((point) => (Number(point.nav) / base - 1) * 100),
    };
  });
  return new Chart(canvas, {
    type: "line",
    data: { labels: results.benchmark?.nav?.map((point) => point.day) ?? [], datasets },
    options: {
      animation: false,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false, axis: "x" },
      plugins: {
        legend: { labels: { color: "#a8b5c8", boxWidth: 16, boxHeight: 3 } },
        tooltip: {
          padding: 12, bodySpacing: 5, boxPadding: 5, usePointStyle: true,
          backgroundColor: "#19283f", borderColor: "#40536d", borderWidth: 1,
          callbacks: {
            label: ({ dataset, parsed }) => parsed.y === null ? "" : `${dataset.label}：${parsed.y.toFixed(2)}%`,
          },
        },
      },
      scales: {
        x: { ticks: { color: "#8291a8", maxRotation: 0, autoSkipPadding: 16 }, grid: { display: false } },
        y: {
          ticks: { color: "#8291a8", maxTicksLimit: 7, callback: (value) => value + "%" },
          grid: { color: "#202d40" },
        },
      },
    },
  });
}

export default function HoldoutChart({ results }: { results: HoldoutResults }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const [failed, setFailed] = useState(false);

  useLayoutEffect(() => {
    const element = canvas.current;
    if (!element) return;
    try {
      if (!element.getContext("2d")) {
        setFailed(true);
        return;
      }
      const chart = drawChart(element, results);
      setFailed(false);
      return () => chart.destroy();
    } catch {
      // Chart.js can register the instance before its first draw fails.
      Chart.getChart(element)?.destroy();
      setFailed(true);
    }
  }, [results]);

  return (
    <div style={{ height: 300, position: "relative" }}>
      <canvas ref={canvas} hidden={failed} role="img" aria-label="各策略与固定权重基准的样本外累计净收益曲线" />
      {failed && <div className="chart-message" role="alert">图表绘制失败。仍可查看下方指标或导出 HTML 报告。</div>}
    </div>
  );
}
