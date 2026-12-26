import { useState } from "react";
import DeferredChart from "./DeferredChart";

type Period = { start: string; end: string; sessions: number };
type Fold = {
  evaluation: Period; training: Period;
  results: Record<string, {
    strategy: { params: Record<string, string | number> };
    metrics: Record<string, string | null>; excess_return?: string;
    nav: { day: string; nav: string }[];
  }>;
};
type Summary = { compounded_return: string; excess_return: string; folds_above_benchmark: number };
export type Run = {
  markdown: string; html: string;
  report: {
    input: Period & {
      synthetic: boolean; source: string; signal_basis: string;
      admission: { admission_sha256: string | null; window_events?: number; window_sha256?: string };
    };
    report_sha256: string; snapshot_sha256: string;
    evaluation: {
      evaluation_sha256: string;
      books: { US: { holdout: Fold; walk_forward: Fold[]; walk_forward_summary: Record<string, Summary> } };
    };
  };
};

const labels: Record<string, string> = {
  "trend-review-v1-price-only": "连续减仓", "trend-review-v1-total-return": "连续减仓",
  "trend-review-v1-transition-once": "状态切换减仓", "trend-review-v1-fixed-target": "固定目标减仓",
  sma: "单均线", "dual-sma": "双均线", momentum: "动量",
  "buy-and-hold": "买入持有", benchmark: "固定权重基准",
};
function format(value?: string | null, pct = false) {
  if (value == null) return "—";
  const rounded = (Number(value) * (pct ? 100 : 1)).toFixed(2);
  return (rounded === "-0.00" ? "0.00" : rounded) + (pct ? "%" : "");
}
function parameter(params: Record<string, string | number>) {
  if (params.reduce_mode === "fixed_target") return "上限 " + params.reduce_target_exposure;
  if (params.reduce_mode) return "保留 " + params.reduce_exposure;
  if (params.slow) return params.fast + " / " + params.slow + " 日";
  return params.lookback ? params.lookback + " 日" : "—";
}

export default function CalibrationResults({ run }: { run: Run }) {
  const [index, setIndex] = useState(-1);
  const { report } = run;
  const { input, evaluation } = report;
  const { holdout, walk_forward, walk_forward_summary } = evaluation.books.US;
  const fold = index < 0 ? holdout : walk_forward[index];
  const { training, evaluation: period, results } = fold;
  const entries = Object.entries(results);
  const chart = Object.fromEntries(entries.map(([id, item]) => [id === "benchmark" ? id : labels[id], item]));
  const demo = input.synthetic;
  const exports = [
    ["JSON", "json", "application/json", JSON.stringify(report, null, 2)],
    ["Markdown", "md", "text/markdown", run.markdown], ["HTML", "html", "text/html", run.html],
  ];
  function download(ext: string, type: string, data: string) {
    const anchor = document.createElement("a");
    anchor.href = URL.createObjectURL(new Blob([data], { type: type + ";charset=utf-8" }));
    anchor.download = ["MU", demo ? "SYNTHETIC" : "formal", report.report_sha256.slice(0, 12)].join("-") + "." + ext;
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(anchor.href), 30000);
  }

  return <section className="results-column cal-results">
    <div className="result-header">
      <div><div className={demo ? "cal-warning" : "eyebrow"}>{demo ? "SYNTHETIC · 合成测试，不代表市场表现" : "正式研究 · " + input.source}</div>
        <h2>样本外校准结果</h2>
        <p>{input.start} — {input.end} · {input.sessions} 日 · {walk_forward.length} 折滚动验证
          {!demo && " · " + (input.signal_basis === "pit_total_return_index" ? "总收益指数信号" : "原价信号") +
            " · 窗口内公司行动 " + input.admission.window_events + " 次"}</p>
      </div>
      <div className="cal-exports">{exports.map(([label, ext, type, data]) =>
        <button className="secondary-button" key={ext} onClick={() => download(ext, type, data)}>导出 {label}</button>)}</div>
    </div>
    <details className="cal-hashes"><summary>复核指纹 · SHA-256</summary>
      {[["准入", input.admission.admission_sha256], ["窗口", input.admission.window_sha256],
        ["快照", report.snapshot_sha256], ["评估", evaluation.evaluation_sha256], ["报告", report.report_sha256]]
        .map(([name, hash]) => hash && <p key={name}>{name} <code>{hash}</code></p>)}
    </details>
    <div className="panel chart-panel">
      <div className="panel-heading"><div><h3>{index < 0 ? "最终独立保留期" : "滚动验证 · 第 " + (index + 1) + " 折"}累计净收益</h3>
        <p>训练 {training.start} — {training.end}　样本外 {period.start} — {period.end}（{period.sessions} 日）</p></div>
        <select aria-label="样本外区间" value={index} onChange={e => setIndex(Number(e.target.value))}>
          <option value={-1}>最终独立保留期</option>
          {walk_forward.map((f, i) => <option key={i} value={i}>第 {i + 1} 折 · {f.evaluation.start}</option>)}
        </select>
      </div>
      <DeferredChart results={chart} />
    </div>
    <div className="panel">
      <h3>策略对比 · {index < 0 ? "最终保留期" : "第 " + (index + 1) + " 折"}</h3>
      <div className="table-scroll"><table><thead><tr>
        {["策略", "参数", "净收益", "相对基准", "最大回撤", "Sharpe", "换手率", "总成本 USD"].map(x => <th key={x}>{x}</th>)}
      </tr></thead><tbody>
        {entries.map(([id, { metrics: m, strategy, excess_return }]) => <tr key={id}>
          <td><b>{labels[id]}</b></td><td>{parameter(strategy.params)}</td>
          <td className={Number(m.total_return) >= 0 ? "positive" : "negative"}>{format(m.total_return, true)}</td>
          <td>{format(excess_return, true)}</td><td>{format(m.max_drawdown, true)}</td>
          <td>{format(m.sharpe)}</td><td>{format(m.turnover, true)}</td><td>{format(m.trading_cost)}</td>
        </tr>)}
      </tbody></table></div>
    </div>
    <div className="panel">
      <h3>滚动验证汇总 · 不含最终保留期</h3>
      <div className="table-scroll"><table><thead><tr>
        <th>策略</th><th>折间复合收益</th><th>相对基准</th><th>跑赢基准折数</th>
      </tr></thead><tbody>
        {Object.entries(walk_forward_summary).map(([id, row]) => <tr key={id}>
          <td>{labels[id]}</td><td>{format(row.compounded_return, true)}</td>
          <td>{id === "benchmark" ? "—" : format(row.excess_return, true)}</td>
          <td>{id === "benchmark" ? "—" : row.folds_above_benchmark + " / " + walk_forward.length}</td>
        </tr>)}
      </tbody></table></div>
    </div>
    <p>所有成交均为模拟，最早按下一交易日收盘价成交。仅供研究。切换区间不会改变导出内容。逐折明细见 JSON，Markdown 提供汇总。</p>
  </section>;
}
