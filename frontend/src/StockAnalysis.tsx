import { useState } from "react";
import { ArrowDownToLine, ArrowRight, ChartNoAxesCombined, Database, Globe, Search, ShieldCheck } from "lucide-react";
import "./stock.css";

type Price = { day: string; close: number; ma5: number | null; ma20: number | null };
type Value = number | null;
type Signal = { status: string; previous: string };
type Report = {
  symbol: string; source: string; currency: string; synthetic: boolean; calendar: string;
  as_of: string; review_day: string; report_sha256: string; prices: Price[];
  indicators: Record<string, Value>; signals: Record<string, Signal>; warnings: string[];
  fundamentals: {
    pe: Value; forward_pe: Value; pe_samples: number; pe_rank_pct: Value; eps_ttm: Value;
    eps_yoy_pct: Value; revenue_yoy_pct: Value; gross_margin_pct: Value;
    earnings_date: string | null; period_end: string | null; observed_on: string | null;
  };
  facts_source: string | null;
  policy: { version: string; scope: string; config: { reduce_mode: string; rsi_period: number; rsi_max: string } };
  decision: {
    rsi: number;
    flat: string; held: string; eligible_count: number; entry_blockers: string[]; held_reason: string;
    selected: string | null; target_weight_pct: Value; current_weight_pct: Value; max_weight_pct: Value;
  };
  disclosures: {day: string; title: string; source: string; kind: string}[];
  backtest: null | {
    start: string; end: string; sessions: number; capital: number; lot: number; fee_bps: number;
    slippage_bps: number; results: Record<string, {return_pct: number; max_drawdown_pct: number;
      fill_count: number; missed_execution_count: number; fees: number; modeled_slippage_cost: number}>;
  };
};

const title: Record<string, string> = {
  sma: "收盘价 > MA20", dual_sma: "MA5 > MA20", momentum: "20 日动量 > 0", buy_and_hold: "买入持有",
};
const modes: Record<string, string> = {
  legacy_half: "每次按比例减仓", transition_once: "进入一票时减仓一次", fixed_target: "固定目标上限",
};
const action: Record<string, string> = { BUY: "买入候选", WAIT: "观望", HOLD: "持有", REDUCE: "减仓", SELL: "退出" };
const label = (s: string) => s === "eligible" ? "满足" : s === "warming_up" ? "预热" : "未满足";
const fmt = (n: Value, suffix = "") => n == null ? "—" : n.toLocaleString("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2}) + suffix;
const pct = (n: Value) => fmt(n, "%");

function Trend({ prices, currency }: { prices: Price[]; currency: string }) {
  const [cursor, setCursor] = useState<number | null>(null);
  const keys = ["close", "ma5", "ma20"] as const;
  const lines = ["#57dcb9", "#eab061", "#81a6ff"];
  const values = prices.flatMap(p => keys.map(key => p[key])).filter((n): n is number => n != null);
  const lo = Math.min(...values), hi = Math.max(...values);
  const span = hi - lo || hi * .02;
  const top = hi + span * .1, bottom = lo - span * .1;
  const x = (i: number) => i * 600 / (prices.length - 1);
  const y = (v: number) => (top - v) / (top - bottom) * 200;
  const index = cursor ?? prices.length - 1;
  const point = prices[index];
  return <div className="stock-chart">
    <div className="stock-legend"><time>{point.day}</time>
      {keys.map((key, i) => <span key={key} style={{color: lines[i]}}>
        {["收盘", "MA5", "MA20"][i]} {fmt(point[key])}</span>)}
    </div>
    <div className="stock-plot">
      <svg viewBox="0 0 600 200" preserveAspectRatio="none" role="img" aria-label={"未复权收盘价、5 日和 20 日均线，单位 " + currency}
        onPointerLeave={() => setCursor(null)} onPointerMove={e => {
          const box = e.currentTarget.getBoundingClientRect();
          setCursor(Math.max(0, Math.min(prices.length - 1, Math.round((e.clientX - box.left) / box.width * (prices.length - 1)))));
        }}>
        {[0, 50, 100, 150, 200].map(h => <path key={h} d={"M0 " + h + "h600"} stroke="#28364a" />)}
        {keys.map((key, i) => <polyline key={key} fill="none" strokeWidth={i ? 1.5 : 2.25} stroke={lines[i]}
          vectorEffect="non-scaling-stroke" points={prices.map((p,j) => p[key] == null ? "" : x(j) + "," + y(p[key])).join(" ")} />)}
        <line x1={x(index)} x2={x(index)} y1={0} y2={200} stroke="#75849b" strokeDasharray="3 4"/>
        <circle cx={x(index)} cy={y(point.close)} r="3.6" stroke="#111c2b" fill={lines[0]} />
      </svg>
      <div>{[0,1,2,3,4].map(i => <span key={i}>{fmt(top-(top-bottom)*i/4)}</span>)}</div>
    </div>
    <div className="stock-dates">{[0,.33,.66,1].map(t => <span key={t}>{prices[Math.round((prices.length-1)*t)].day.slice(5)}</span>)}</div>
    <input className="stock-scrub" type="range" min={0} max={prices.length - 1} value={index}
      aria-label="逐日查看行情" aria-valuetext={point.day + " " + point.close}
      onChange={e => setCursor(Number(e.target.value))} />
  </div>;
}

function Metrics({ items }: {items: [string, string][]}) {
  return <dl className="stock-metrics">{items.map(([name,value]) =>
    <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>;
}

function save(report: Report, raw: string) {
  const url = URL.createObjectURL(new Blob([raw], {type:"application/json"}));
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = report.symbol.replace(":", "-") + "-" + report.as_of + ".json";
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function Results({ report: r, raw }: {report: Report; raw: string}) {
  const { indicators: m, fundamentals: f, decision: d, backtest: b } = r;
  const last = r.prices.at(-1)!;
  const delta = (last.close / r.prices.at(-2)!.close - 1) * 100;
  return <div className="stock-results">
    <div className="stock-meta">
      <div><strong>{r.symbol}</strong>{r.synthetic && <b className="stock-tag">合成示例</b>}
        <span>{r.as_of} 收盘 · {r.source} · 未复权 · {r.prices.length} 日</span></div>
      <button className="secondary-button" onClick={() => save(r, raw)}><ArrowDownToLine size={15}/>导出 JSON</button>
    </div>
    <div className="stock-columns">
      <section className="panel">
        <div className="stock-price">{fmt(last.close)} <span>{r.currency}</span>
          <small className={delta >= 0 ? "positive" : "negative"}>{delta > 0 ? "+" : ""}{pct(delta)}</small></div>
        <Trend prices={r.prices} currency={r.currency}/>
      </section>
      <section className="panel stock-summary">
        <div className="panel-heading"><h3>仓位情景</h3><span>{d.eligible_count} / 3 项趋势条件满足</span></div>
        <p>{r.policy.scope === "price_only" ? "仅价格 · 不含财务筛选" : "价格与基本面复核"} · {modes[r.policy.config.reduce_mode]}</p>
        <div className="stock-actions">{[[d.flat,"空仓"],[d.held,"已持有"]].map(([code,scenario]) =>
          <div key={scenario} className={d.selected === code ? "chosen" : ""}>
            <small>{scenario}</small><strong className={"act-" + code}>{action[code]}</strong><span>{code}</span>
          </div>)}</div>
        {d.selected && <p>当前 {pct(d.current_weight_pct)} · 目标 {d.target_weight_pct == null ? "未设置上限" : pct(d.target_weight_pct)}</p>}
        <p>持仓判断依据为{d.held_reason}。</p>
        <b>{d.entry_blockers.length ? "暂缓新开仓的原因" : "通过开仓筛选，仍需人工复核"}</b>
        <ul>{d.entry_blockers.map(x => <li key={x}>{x}</li>)}</ul>
        <details><summary>查看情景规则</summary><p>空仓需三票且 RSI 低于 {r.policy.config.rsi_max}。{r.policy.scope === "full_review" && "还需通过盈利、估值和财报日筛选。"}持仓两票及以上保留，一票按所选规则处理，零票退出。仓位受上限约束。情景仅供研究。</p></details>
      </section>
    </div>
    <div className="stock-pair">
      <section className="panel"><h3>趋势与风险</h3>
        <div className="stock-votes"><div><span>信号条件</span><span>前一日</span><span>最新</span></div>
          {Object.entries(r.signals).map(([name,s]) => <div key={name}><b>{title[name]}</b>
            <span>{label(s.previous)}</span><span className={s.status === "eligible" ? "positive" : "negative"}>{label(s.status)}</span></div>)}
        </div>
        <Metrics items={[["20 日动量",pct(m.momentum_pct)],["MA20 乖离",pct(m.bias_pct)],["RSI " + r.policy.config.rsi_period,fmt(d.rsi)],
          ["MACD / 信号线",fmt(m.macd) + " / " + fmt(m.macd_signal)],["ADX 14",fmt(m.adx14)],["ATR 14",fmt(m.atr14)],
          ["20 日年化波动",pct(m.volatility_pct)],["区间最大回撤",pct(m.max_drawdown_pct)]]}/>
      </section>
      <section className="panel"><h3>盈利、估值与事件</h3>
        <div className="stock-event"><span>预计财报日</span><strong>{f.earnings_date ?? "待核实"}</strong></div>
        <Metrics items={[["滚动市盈率",fmt(f.pe,"×")],["预期市盈率",fmt(f.forward_pe,"×")],
          ["市盈率分位 · " + f.pe_samples + " 样本",pct(f.pe_rank_pct)],["过去 12 个月 EPS",fmt(f.eps_ttm)],
          ["季度营收同比",pct(f.revenue_yoy_pct)],["季度 EPS 同比",pct(f.eps_yoy_pct)],["季度毛利率",pct(f.gross_margin_pct)],["报告期末",f.period_end ?? "—"]]}/>
        <p>{r.facts_source ? "来源 " + r.facts_source + " · 采集于 " + f.observed_on : "未提供基本面数据"}。缺失值以 — 显示。</p>
        <details><summary>本地披露记录（{r.disclosures.length}）</summary>
          {r.disclosures.map((x,i) => <p key={i}>{x.day} · {x.source} · {x.kind} · {x.title}</p>)}
          {!r.disclosures.length && <p>本次没有读取到披露。可通过 sync-disclosures 同步后在本地模式查看。</p>}</details>
      </section>
    </div>
    <section className="panel"><h3>价格策略历史回放</h3>
      {b ? <>
        <p>{b.start} 至 {b.end} · {b.sessions} 个交易日 · 初始资金 {b.capital.toLocaleString()} {r.currency} · 单边手续费和滑点各 5 bp</p>
        <div className="table-scroll"><table><thead><tr><th>策略</th><th>净收益</th><th>最大回撤</th><th>成交 / 未成交</th><th>费用及滑点</th></tr></thead><tbody>
          {Object.entries(b.results).map(([key,s]) => <tr key={key}><td>{title[key]}</td>
            <td className={s.return_pct >= 0 ? "positive" : "negative"}>{pct(s.return_pct)}</td>
            <td>{pct(s.max_drawdown_pct)}</td><td>{s.fill_count} / {s.missed_execution_count}</td><td>{fmt(s.fees + s.modeled_slippage_cost)}</td></tr>)}
        </tbody></table></div>
        <p>按下一交易日收盘模拟。仅回放价格规则，不使用当前财报或仓位。未计公司行动，未做样本外验证。</p>
      </> : <p>至少 22 个交易日才能进行回放。</p>}
    </section>
    <section className="stock-notes"><strong>数据范围</strong> · {r.calendar} · {r.policy.version} · 评估日 {r.review_day} · 指纹 {r.report_sha256.slice(0,12)}
      {r.warnings.map(w => <p key={w}>{w}</p>)}
      <p>本页没有下单功能。请核实拆股、分红、重大公告与最新价格，历史收益不能预测未来。</p>
    </section>
  </div>;
}

export default function StockAnalysis({onlineEnabled}: {onlineEnabled: boolean}) {
  const [symbol, setSymbol] = useState("MU");
  const [source, setSource] = useState("");
  const [online, setOnline] = useState(false);
  const [weight, setWeight] = useState("");
  const [cap, setCap] = useState("");
  const [scope, setScope] = useState("full_review");
  const [reduceMode, setReduceMode] = useState("legacy_half");
  const [factor, setFactor] = useState("0.5");
  const [target, setTarget] = useState("0.5");
  const [period, setPeriod] = useState("14");
  const [threshold, setThreshold] = useState("75");
  const [file, setFile] = useState<File | null>(null);
  const [result, setResult] = useState<{report: Report; raw: string} | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function run(demo: boolean) {
    setError(""); setResult(null); setBusy(true);
    try {
      const mode = demo ? "demo" : online ? "online" : "local";
      const headers: Record<string,string> = {"Content-Type":"application/json"};
      if (mode === "online") headers["X-StockLab-Quotes"] = "once";
      if (mode === "local" && file && file.size > 100_000) throw new Error("基本面文件应小于 100 KB");
      const response = await fetch("/api/analysis", { method:"POST", headers,
        body:JSON.stringify({mode, symbol:demo ? "US:DEMO" : symbol,
          source:mode === "local" ? source.trim() || null : null,
          scope, reduce_mode:reduceMode, rsi_period:Number(period), rsi_max:threshold,
          reduce_exposure:reduceMode === "fixed_target" ? "0.5" : factor,
          reduce_target_exposure:reduceMode === "fixed_target" ? target : "0.5",
          current_weight_pct:weight || null, max_weight_pct:cap || null,
          facts:mode === "local" && file ? JSON.parse(await file.text()) : null}) });
      // Keep the exact JSON for export. Re-serializing 1.0 as 1 changes the report fingerprint.
      const raw = await response.text();
      const data = JSON.parse(raw);
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "请检查输入字段及其取值范围");
      setResult({report:data, raw});
    } catch (e) {setError(e instanceof SyntaxError ? "无法解析 JSON，请检查文件" : e instanceof Error ? e.message : "分析失败");}
    finally {setBusy(false);}
  }

  return <section className="page-wrap stock">
    <div className="page-heading"><div><div className="eyebrow">STOCK ANALYSIS</div><h1>单股分析</h1>
      <p>比较空仓与持仓条件，查看趋势、财报风险和历史表现。</p></div>
      <button className="secondary-button" disabled={busy} onClick={() => run(true)}><ChartNoAxesCombined size={16}/>查看合成示例</button>
    </div>
    <form className="panel stock-form" onChange={() => {setResult(null);setError("");}}
      onSubmit={e => {e.preventDefault(); void run(false);}}>
      <fieldset disabled={busy}>
        <label>股票代码<input required maxLength={24} value={symbol} onChange={e => setSymbol(e.target.value)} placeholder="MU 或 CN:600519"/></label>
        <label>当前仓位 %<input type="number" min="0" max="100" step=".0001" placeholder="留空看两种情景" value={weight} onChange={e => setWeight(e.target.value)}/></label>
        <label>仓位上限 %<input type="number" min="0" max="100" step=".0001" placeholder="可选" value={cap} onChange={e => setCap(e.target.value)}/></label>
        <button type="submit" className="primary-button"><Search size={15}/>{busy ? "分析中…" : online ? "联网分析" : "分析本地行情"}<ArrowRight size={15}/></button>
      </fieldset>
      <details className="stock-policy">
        <summary>策略设置 · {scope === "full_review" ? "价格与基本面" : "仅价格"} · {modes[reduceMode]}</summary>
        <fieldset disabled={busy}>
          <label>筛选范围<select value={scope} onChange={e => setScope(e.target.value)}>
            <option value="full_review">价格与基本面</option><option value="price_only">仅价格</option>
          </select></label>
          <label>一票减仓规则<select value={reduceMode} onChange={e => setReduceMode(e.target.value)}>
            {Object.entries(modes).map(([k,v]) => <option key={k} value={k}>{v}</option>)}
          </select></label>
          {reduceMode === "fixed_target"
            ? <label>固定目标比例（0–1）<input type="number" min="0" max="1" step="any" required value={target} onChange={e => setTarget(e.target.value)}/></label>
            : <label>减仓后保留比例（0–1）<input type="number" min="0" max="1" step="any" required value={factor} onChange={e => setFactor(e.target.value)}/></label>}
          <label>RSI 周期<input type="number" min="2" max="249" required value={period} onChange={e => setPeriod(e.target.value)}/></label>
          <label>RSI 开仓阈值<input type="number" min="1" max="100" step="any" required value={threshold} onChange={e => setThreshold(e.target.value)}/></label>
        </fieldset>
        <p>比例 0.5 表示 50%。仅价格模式跳过财务筛选，适用于和历史校准结果对照。</p>
      </details>
      <div className="stock-mode">
        {onlineEnabled ? <label><input type="checkbox" checked={online} disabled={busy} onChange={e => {setFile(null);setOnline(e.target.checked);}}/>美股联网查询</label>
          : <span><Database size={14}/>只读本地日线</span>}
        {online ? <span><Globe size={14}/>每次最多消耗 5 次 Alpha Vantage 请求，不发送仓位数据</span>
          : <details><summary>自定义行情来源与基本面</summary>
              <label>行情来源<input disabled={busy} placeholder="自动选择市场默认源" value={source} onChange={e => setSource(e.target.value)}/></label>
              <label>基本面 JSON<input type="file" disabled={busy} accept=".json" onChange={e => setFile(e.target.files?.[0] ?? null)}/></label>
            </details>}
      </div>
    </form>
    {error && <div className="stock-error" role="alert">{error}</div>}
    {busy ? <div role="status" className="stock-notes">正在校验交易日与数据来源…</div>
      : result ? <Results {...result}/> : <div className="stock-start">
        <div><span className="panel-kicker">01 / DATA</span><h3>准备日线</h3>
          <p>本地分析需要至少 21 个连续交易日。安装交易日历后，用命令行同步行情或导入 CSV。</p>
          <code>python3 stocklab.py fetch-us US:MU</code></div>
        <div><span className="panel-kicker">02 / REVIEW</span><h3>选择研究场景</h3><p>空仓填 0，已有持仓填写市值占组合的百分比。也可直接查看合成示例，无需配置密钥。</p>
          <span className="stock-mode"><ShieldCheck size={15}/>只做研究，不连接券商</span></div>
        {!onlineEnabled && <p>美股联网分析需在本机服务端配置 STOCKLAB_AV_KEY 和 STOCKLAB_WEB_QUOTES=1，不要在网页输入密钥。</p>}
      </div>}
  </section>;
}
