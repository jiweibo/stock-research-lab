import { lazy, Suspense, useEffect, useState } from "react";
import type { ReactNode } from "react";
import type { HoldoutResults } from "./HoldoutChart";
import {
  Activity, ArrowDownToLine, ArrowRight, BarChart3, CheckCircle2, ChevronDown,
  CircleHelp, Clock3, Database, FileJson2, FlaskConical, LayoutDashboard,
  LockKeyhole, Play, RefreshCw, ShieldCheck, TrendingUp, Upload, WalletCards, XCircle,
} from "lucide-react";

const StockAnalysis = lazy(() => import("./StockAnalysis").catch(() => ({
  default: () => <div className="alert-error" role="alert">单股页面加载失败，请刷新后重试。</div>,
})));

type Strategy = {
  name: string; label: string; description: string; history_length: number;
  parameters: Array<{ name: string; label: string; type: string; minimum: number; maximum: number; default: number }>;
};
type Evaluation = {
  evaluation_sha256: string;
  config: { validation: { objective: string }; candidates: Array<{ id: string; name: string }> };
  books: Record<string, any>;
  sources: Record<string, string>;
};

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, init);
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.detail || "请求失败：HTTP " + response.status);
  }
  return response.json() as Promise<T>;
}

function pct(value: unknown) {
  if (value === null || value === undefined) return "—";
  return (Number(value) * 100).toFixed(2) + "%";
}
function num(value: unknown, digits = 2) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
  return Number(value).toFixed(digits);
}
function shortHash(value?: string) { return value ? value.slice(0, 12) + "…" : "—"; }

export default function App() {
  const [page, setPage] = useState<"overview" | "strategy" | "stock">("overview");
  const [health, setHealth] = useState<any>(null);
  const [overview, setOverview] = useState<any>(null);
  const [strategies, setStrategies] = useState<Strategy[]>([]);
  const [evaluation, setEvaluation] = useState<Evaluation | null>(null);
  const [market, setMarket] = useState("CN");
  const [snapshotFile, setSnapshotFile] = useState<File | null>(null);
  const [configText, setConfigText] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    Promise.all([api("/api/health"), api("/api/overview"), api<{ items: Strategy[] }>("/api/strategies")])
      .then(([h, o, s]) => { setHealth(h); setOverview(o); setStrategies(s.items); })
      .catch((e) => setError(e.message));
  }, []);

  // The demo payload includes a full snapshot. Only the editor needs its defaults.
  useEffect(() => {
    if (page !== "strategy" || loading || configText !== null) return;
    const controller = new AbortController();
    api<{ config: unknown }>("/api/demo/inputs", { signal: controller.signal })
      .then(({ config }) => {
        if (!controller.signal.aborted) setConfigText(JSON.stringify(config, null, 2));
      })
      .catch((e) => { if (!controller.signal.aborted) setError(e.message); });
    return () => controller.abort();
  }, [page, loading, configText]);

  const currentBook = evaluation?.books?.[market] ?? (Object.values(evaluation?.books ?? {})[0] as any);
  const currentMarket = evaluation?.books?.[market] ? market : Object.keys(evaluation?.books ?? {})[0];
  const holdout = currentBook?.holdout;
  const results = holdout?.results ?? {};
  const resultRows = Object.entries(results).map(([id, value]: [string, any]) => ({ id, ...value }));

  async function runDemo() {
    setLoading(true); setError("");
    try {
      const data = await api<Evaluation>("/api/demo/evaluation");
      setEvaluation(data);
      setConfigText(JSON.stringify(data.config, null, 2));
      const firstMarket = Object.keys(data.books)[0];
      if (firstMarket) setMarket(firstMarket);
    } catch (e) { setError(e instanceof Error ? e.message : "演示运行失败"); }
    finally { setLoading(false); }
  }

  async function runUploaded() {
    if (!snapshotFile) { setError("请先选择由 portfolio freeze 生成的冻结快照 JSON。"); return; }
    if (!configText?.trim()) { setError("请填写评估配置 JSON。"); return; }
    setLoading(true); setError("");
    try {
      const [snapshot, config] = await Promise.all([
        snapshotFile.text().then(JSON.parse),
        Promise.resolve().then(() => JSON.parse(configText)),
      ]);
      const data = await api<Evaluation>("/api/evaluations", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ snapshot, config }),
      });
      setEvaluation(data);
      const firstMarket = Object.keys(data.books)[0];
      if (firstMarket) setMarket(firstMarket);
    } catch (e) { setError(e instanceof Error ? e.message : "评估运行失败，请检查 JSON 配置和快照。"); }
    finally { setLoading(false); }
  }

  async function exportReport() {
    if (!evaluation) return;
    setExporting(true); setError("");
    try {
      const response = await fetch("/api/evaluations/report", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ evaluation }),
      });
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(body.detail || "导出失败：HTTP " + response.status);
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = "stocklab-evaluation-" + new Date().toISOString().slice(0, 10) + ".html";
      anchor.click();
      URL.revokeObjectURL(url);
    } catch (e) { setError(e instanceof Error ? e.message : "报告导出失败"); }
    finally { setExporting(false); }
  }

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand"><div className="brand-mark"><Activity size={19} /></div><div><strong>STOCK LAB</strong><span>RESEARCH CONSOLE</span></div></div>
        <div className="workspace-label">WORKSPACE</div>
        <button className={"nav-item " + (page === "overview" ? "active" : "")} onClick={() => setPage("overview")}><LayoutDashboard size={17} />研究总览</button>
        <button className={"nav-item " + (page === "strategy" ? "active" : "")} onClick={() => setPage("strategy")}><FlaskConical size={17} />策略研究</button>
        <button title="单股分析" className={"nav-item " + (page === "stock" ? "active" : "")} onClick={() => setPage("stock")}><TrendingUp size={17} />单股分析</button>
        <div className="workspace-label nav-spacer">TRADING</div>
        <div className="nav-disabled"><WalletCards size={17} /><span>组合管理</span><small>后续版本</small></div>
        <div className="nav-disabled"><BarChart3 size={17} /><span>模拟交易</span><small>后续版本</small></div>
        <div className="sidebar-bottom">
          <div className="safe-card"><ShieldCheck size={17} /><div><b>本地研究模式</b><span>不连接券商 · 不发送订单</span></div></div>
          <div className="version-line"><span>VERSION</span><b>{health?.version ?? "—"}</b></div>
        </div>
      </aside>

      <main className="main-content">
        <header className="topbar">
          <div className="breadcrumb">Stock Research Lab <span>/</span> {page === "overview" ? "研究总览" : page === "stock" ? "单股分析" : "策略研究"}</div>
          <div className="topbar-right"><span className="local-pill"><span className="status-dot" /> LOCAL INSTANCE</span><button className="icon-button" title="刷新状态" onClick={() => window.location.reload()}><RefreshCw size={16} /></button></div>
        </header>

        {error && <div className="alert-error"><XCircle size={17} /><span>{error}</span><button onClick={() => setError("")}>关闭</button></div>}

        {page === "stock" ? (
          <Suspense fallback={<div className="page-wrap" role="status">正在打开单股分析…</div>}>
            <StockAnalysis onlineEnabled={overview?.market_data_network_access === true} />
          </Suspense>
        ) : page === "overview" ? (
          <section className="page-wrap">
            <div className="page-heading"><div><div className="eyebrow">RESEARCH WORKSPACE</div><h1>研究总览</h1><p>选择单股分析查看趋势与风险，或比较多种策略的历史表现。</p></div><button className="primary-button" onClick={() => setPage("strategy")}><FlaskConical size={16} />进入策略研究<ArrowRight size={16} /></button></div>
            <div className="hero-panel"><div className="hero-copy"><div className="hero-tag"><span className="status-dot" /> RESEARCH ENGINE READY</div><h2>把策略想法变成<br /><em>可验证的研究结果。</em></h2><p>基于点时数据快照执行策略比较、滚动验证和最终样本外评估。所有演示均使用合成数据。</p><button className="hero-button" onClick={() => { setPage("strategy"); void runDemo(); }} disabled={loading}><Play size={15} />运行合成评估<ArrowRight size={15} /></button></div><div className="hero-art"><div className="orbit orbit-one" /><div className="orbit orbit-two" /><div className="orbit-core"><TrendingUp size={36} /></div><div className="float-chip chip-a">OUT-OF-SAMPLE</div><div className="float-chip chip-b">POINT-IN-TIME</div><div className="float-chip chip-c">REPRODUCIBLE</div></div></div>
            <div className="stats-grid">
              <Stat icon={<Activity size={18} />} label="研究引擎" value={health?.status === "ok" ? "运行正常" : "连接中"} note="本地 Python Runtime" tone="green" />
              <Stat icon={<FlaskConical size={18} />} label="内置策略" value={strategies.length + " 种"} note="Fixed / SMA / Dual SMA / Momentum" />
              <Stat icon={<Database size={18} />} label="行情数据库" value={overview?.research_database === "present" ? "已初始化" : "未初始化"} note="只读取状态，不自动创建" />
              <Stat icon={<LockKeyhole size={18} />} label="交易连接" value="未启用" note="无券商写入 API" tone="muted" />
            </div>
            <div className="section-title-row"><div><h3>研究工作流</h3><p>当前版本已开放的能力</p></div><span className="subtle-label">V1 · STRATEGY LAB</span></div>
            <div className="workflow-grid">
              <Workflow icon={<FileJson2 />} number="01" title="冻结研究快照" desc="由现有 CLI 生成带校验指纹的点时组合快照。" status="CLI 已支持" />
              <Workflow icon={<FlaskConical />} number="02" title="策略参数评估" desc="比较多个候选策略，并在训练窗口内选择参数。" status="Web 已支持" active />
              <Workflow icon={<TrendingUp />} number="03" title="样本外分析" desc="查看 Walk-forward 与最终保留集表现。" status="Web 已支持" active />
              <Workflow icon={<ArrowDownToLine />} number="04" title="导出研究报告" desc="生成包含曲线、指标和逐轮明细的 HTML 报告。" status="Web 已支持" active />
            </div>
            <div className="notice-panel"><CircleHelp size={18} /><div><b>数据与交易边界</b><p>单股分析默认读取本地日线。美股联网查询需要单独启用。所有页面均不连接券商、不创建订单。</p></div></div>
          </section>
        ) : (
          <section className="page-wrap">
            <div className="page-heading"><div><div className="eyebrow">STRATEGY EVALUATION</div><h1>策略研究工作台</h1><p>使用同一份冻结快照，对候选策略执行参数选择、滚动验证和最终样本外比较。</p></div><button className="secondary-button" onClick={runDemo} disabled={loading}><RefreshCw size={15} />载入合成示例</button></div>
            <div className="strategy-layout">
              <div className="control-column">
                <div className="panel"><div className="panel-heading"><div><span className="panel-kicker">01 / INPUT</span><h3>评估输入</h3></div><FileJson2 size={19} /></div>
                  <button className="demo-button" onClick={runDemo} disabled={loading}><Play size={15} />{loading ? "评估运行中…" : "运行合成示例"}<ArrowRight size={15} /></button>
                  <div className="divider-label"><span>或使用自己的数据</span></div>
                  <FilePicker label="冻结快照" hint="portfolio freeze 输出的 snapshot.json" file={snapshotFile} onChange={setSnapshotFile} />
                  <label className="config-editor"><span>评估配置 JSON <small>可直接修改候选策略、参数网格和验证窗口</small></span><textarea value={configText ?? ""} onChange={(event) => setConfigText(event.target.value)} rows={13} spellCheck={false} /></label>
                  <button className="primary-button full-button" onClick={runUploaded} disabled={loading || !snapshotFile || !configText?.trim()}><Upload size={15} />运行我的评估</button>
                  <p className="helper-text">文件仅发送至本机 API 临时处理；快照会校验 schema 与 SHA-256，不写入项目数据库。</p>
                </div>
                <div className="panel strategy-list-panel"><div className="panel-heading"><div><span className="panel-kicker">02 / CATALOG</span><h3>内置策略</h3></div><span className="count-badge">{strategies.length}</span></div>
                  {strategies.map((item) => <div className="strategy-item" key={item.name}><div className="strategy-icon"><TrendingUp size={15} /></div><div className="strategy-info"><b>{item.label}</b><span>{item.name} · history {item.history_length}</span><p>{item.description}</p></div></div>)}
                </div>
              </div>

              <div className="results-column">
                {!evaluation ? <div className="empty-state"><div className="empty-icon"><FlaskConical size={27} /></div><h3>等待评估结果</h3><p>运行合成示例，或上传自己的冻结快照与评估配置。<br />系统会展示最终样本外曲线和策略指标。</p><button className="secondary-button" onClick={runDemo} disabled={loading}><Play size={15} />开始体验</button></div> : (
                  <>
                    <div className="result-header"><div><div className="eyebrow">EVALUATION COMPLETE</div><h2>样本外评估结果</h2><p>结果指纹 <code>{shortHash(evaluation.evaluation_sha256)}</code></p></div><button className="secondary-button" onClick={exportReport} disabled={exporting}><ArrowDownToLine size={15} />{exporting ? "生成中…" : "导出 HTML"}</button></div>
                    <div className="result-meta"><span><CheckCircle2 size={14} /> SHA-256 校验结果</span><span>价格源：{evaluation.sources?.price_source ?? "—"}</span><span>选参目标：{evaluation.config?.validation?.objective ?? "—"}</span></div>
                    <div className="market-tabs">{Object.keys(evaluation.books).map((key) => <button key={key} className={currentMarket === key ? "selected" : ""} onClick={() => setMarket(key)}>{key === "CN" ? "A 股 · CNY" : "美股 · USD"}</button>)}</div>
                    {holdout && <>
                      <div className="metric-grid">
                        <Metric label="样本外区间" value={holdout.evaluation.start + " — " + holdout.evaluation.end} note={holdout.evaluation.sessions + " 个交易日"} />
                        <Metric label="候选策略数" value={String(Object.keys(results).filter((x) => x !== "benchmark").length)} note="另含固定权重基准" />
                        <Metric label="滚动验证" value={(currentBook.walk_forward?.length ?? 0) + " 轮"} note="训练与验证按时间顺序" />
                        <Metric label="预热窗口" value={currentBook.warmup_sessions + " 日"} note="由最长策略历史长度决定" />
                      </div>
                      <div className="panel chart-panel"><div className="panel-heading"><div><span className="panel-kicker">03 / PERFORMANCE</span><h3>最终样本外累计收益</h3></div><span className="chart-unit">累计净收益 · %</span></div>
                        {resultRows.length ? (
                          <DeferredChart results={results} />
                        ) : <div className="chart-message">暂无收益数据</div>}
                      </div>
                      <div className="panel"><div className="panel-heading"><div><span className="panel-kicker">04 / COMPARISON</span><h3>策略指标对比</h3></div><span className="chart-unit">本币：{currentBook.currency}</span></div>
                        <div className="table-scroll"><table><thead><tr><th>策略</th><th>净收益</th><th>超额收益</th><th>最大回撤</th><th>Sharpe</th><th>换手率</th><th>交易成本</th></tr></thead><tbody>{resultRows.map((row) => <tr key={row.id}><td><b>{row.id === "benchmark" ? "固定权重基准" : row.id}</b><small>{row.strategy?.name} · {JSON.stringify(row.strategy?.params ?? {})}</small></td><td className={Number(row.metrics?.total_return) >= 0 ? "positive" : "negative"}>{pct(row.metrics?.total_return)}</td><td>{row.excess_return === undefined ? "—" : pct(row.excess_return)}</td><td className="negative">{pct(row.metrics?.max_drawdown)}</td><td>{num(row.metrics?.sharpe)}</td><td>{pct(row.metrics?.turnover)}</td><td>{num(row.metrics?.trading_cost, 2)}</td></tr>)}</tbody></table></div>
                      </div>
                      <div className="panel"><div className="panel-heading"><div><span className="panel-kicker">05 / WALK-FORWARD</span><h3>滚动验证汇总</h3></div><span className="chart-unit">独立窗口收益连乘</span></div>
                        <div className="table-scroll"><table><thead><tr><th>策略</th><th>累计收益</th><th>相对基准</th><th>跑赢基准轮数</th></tr></thead><tbody>{Object.entries(currentBook.walk_forward_summary ?? {}).map(([id, row]: [string, any]) => <tr key={id}><td><b>{id === "benchmark" ? "固定权重基准" : id}</b></td><td>{pct(row.compounded_return)}</td><td>{id === "benchmark" ? "—" : pct(row.excess_return)}</td><td>{id === "benchmark" ? "—" : row.folds_above_benchmark}</td></tr>)}</tbody></table></div>
                      </div>
                      <div className="footnote"><ShieldCheck size={15} /><span>仅为离线历史数据模拟结果，不代表未来收益或真实可成交价格。查看保留集后再调整参数会引入样本选择偏差。</span></div>
                    </>}
                  </>
                )}
              </div>
            </div>
          </section>
        )}
      </main>
    </div>
  );
}

function DeferredChart({ results }: { results: HoldoutResults }) {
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

function Stat({ icon, label, value, note, tone = "blue" }: { icon: ReactNode; label: string; value: string; note: string; tone?: string }) {
  return <div className="stat-card"><div className={"stat-icon " + tone}>{icon}</div><span>{label}</span><strong>{value}</strong><small>{note}</small></div>;
}
function Workflow({ icon, number, title, desc, status, active = false }: { icon: ReactNode; number: string; title: string; desc: string; status: string; active?: boolean }) {
  return <div className={"workflow-card " + (active ? "workflow-active" : "")}><div className="workflow-top"><span>{number}</span><div>{icon}</div></div><h4>{title}</h4><p>{desc}</p><small>{active ? <CheckCircle2 size={13} /> : <Clock3 size={13} />}{status}</small></div>;
}
function Metric({ label, value, note }: { label: string; value: string; note: string }) {
  return <div className="metric-card"><span>{label}</span><strong>{value}</strong><small>{note}</small></div>;
}
function FilePicker({ label, hint, file, onChange }: { label: string; hint: string; file: File | null; onChange: (file: File | null) => void }) {
  return <label className="file-picker"><span>{label}</span><div className="file-drop"><Upload size={16} /><div><b>{file?.name ?? "选择 JSON 文件"}</b><small>{file ? (file.size / 1024).toFixed(1) + " KB" : hint}</small></div><ChevronDown size={15} /></div><input type="file" accept=".json,application/json" onChange={(event) => onChange(event.target.files?.[0] ?? null)} /></label>;
}
