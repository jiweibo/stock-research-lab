import { useEffect, useState } from "react";
import type { HoldoutResults } from "./HoldoutChart";

export default function DeferredChart({ results }: { results: HoldoutResults }) {
  const [module, setModule] = useState<typeof import("./HoldoutChart") | null>();

  useEffect(() => {
    let active = true;
    import("./HoldoutChart")
      .catch(() => null)
      .then((loaded) => { if (active) setModule(loaded); });
    return () => { active = false; };
  }, []);

  if (module === undefined) {
    return <div className="chart-message" role="status">正在加载收益曲线…</div>;
  }
  if (module === null) {
    return <div className="chart-message" role="alert">图表加载失败。仍可查看下方指标或导出 HTML 报告。</div>;
  }
  const Chart = module.default;
  return <Chart results={results} />;
}
