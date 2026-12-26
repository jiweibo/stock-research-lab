import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Play, RefreshCw } from "lucide-react";
import CalibrationResults from "./CalibrationResults";
import type { Run } from "./CalibrationResults";
import "./calibration.css";

type Batch = {
  admission_sha256: string; source: string; corporate_actions: "raw" | "total-return";
  start: string; end: string; sessions: number; dividends: number; splits: number;
};
type Inventory = { items: Batch[]; invalid: number };

const windows = [
  ["lookback_sessions", "回看交易日", 756, 2, 3500], ["train_sessions", "训练天数", 126, 2, 1000],
  ["test_sessions", "验证天数", 21, 2, 250], ["holdout_sessions", "保留天数", 126, 2, 1000],
] as const;
const policy = [
  ["rsi_period", "RSI 周期", 14, 2, 249], ["rsi_max", "RSI 上限", 75, 1, 100],
  ["max_exposure", "最大敞口", 1, 0, 1], ["fixed_target_exposure", "固定目标上限", 0.5, 0, 1],
  ["legacy_reduce_factor", "连续减仓保留比例", 0.5, 0, 1], ["transition_reduce_factor", "一次减仓保留比例", 0.5, 0, 1],
] as const;
const costs = [
  ["capital", "初始资金 · USD", 100000, 1, 1e12], ["min_fee", "最低费用 · USD", 0, 0, 1e6],
  ["fee_bps", "手续费 · bp", 5, 0, 1000], ["sell_fee_bps", "卖出附加费 · bp", 0, 0, 1000],
  ["slippage_bps", "滑点 · bp", 5, 0, 1000],
] as const;
const integers = new Set<string>([...windows.map(([name]) => name), "rsi_period"]);

function fields(entries: readonly (readonly [string, string, number, number, number])[], formal = false) {
  return <div className="cal-fields">{entries.map(([name, label, value, min, max]) =>
    <label key={name}>{label}<input required name={name} type="number" defaultValue={value}
      min={formal && name === "lookback_sessions" ? 756 : min} max={max}
      step={integers.has(name) ? 1 : "any"} /></label>)}</div>;
}

function Workspace({ demo }: { demo: boolean }) {
  const [inventory, setInventory] = useState<Inventory>();
  const [batchId, setBatchId] = useState("");
  const [pin, setPin] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [run, setRun] = useState<Run>();
  const batch = inventory?.items.find(item => item.admission_sha256 === batchId);
  const verified = batch?.admission_sha256 === pin.trim();

  useEffect(() => {
    if (demo) return;
    const controller = new AbortController();
    fetch("/api/calibration/admissions", { signal: controller.signal, cache: "no-store" })
      .then(async res => {
        if (!res.ok) throw new Error();
        const data: Inventory = await res.json();
        if (!controller.signal.aborted) setInventory(data);
      })
      .catch(() => { if (!controller.signal.aborted) setError("无法读取准入批次，请检查本地研究库后刷新。"); });
    return () => controller.abort();
  }, [demo, refresh]);

  function clear() {
    setRun(undefined);
    setError("");
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || (!demo && (!batch || !verified))) return;
    const data = new FormData(event.currentTarget);
    const options: Record<string, string | number> = { objective: String(data.get("objective")) };
    for (const [name] of [...windows, ...policy, ...costs]) {
      options[name] = integers.has(name) ? Number(data.get(name)) : String(data.get(name));
    }
    const input = !batch ? { mode: "synthetic" } : {
      mode: "formal", source: batch.source, admission: pin.trim(), corporate_actions: batch.corporate_actions,
    };
    clear();
    setBusy(true);
    try {
      const response = await fetch("/api/calibration/run", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...input, ...options }),
      });
      const result = await response.json();
      if (!response.ok) {
        setError(typeof result.detail === "string" ? result.detail : "请检查窗口和参数，金额与比例请填写十进制数。");
        return;
      }
      const info = result.report.input;
      if (info.synthetic !== demo || info.admission.mode !== input.mode ||
          info.admission.admission_sha256 !== (demo ? null : input.admission)) {
        throw new Error();
      }
      setRun(result);
    } catch {
      setError("无法确认本次校准结果，请检查本地服务后重试。");
    } finally {
      setBusy(false);
    }
  }

  return <>
    <form onSubmit={submit} onChange={clear}>
      <fieldset disabled={busy} className="cal-setup">
        <section className="panel">
          <div className="panel-heading"><h3>{demo ? "合成演示" : "已准入批次"}</h3>
            {!demo && <button type="button" className="icon-button" aria-label="刷新批次" onClick={() => {
              clear(); setBatchId(""); setPin(""); setInventory(undefined); setRefresh(refresh + 1);
            }}><RefreshCw size={15} /></button>}
          </div>
          {demo ? <p className="cal-warning">SYNTHETIC · 虚构工作日与价格，仅验证流程。不会读取研究库或处理公司行动。</p> : <>
            {!inventory && !error && <p role="status">正在读取批次…</p>}
            {inventory && inventory.invalid > 0 && <p className="cal-warning">已排除 {inventory.invalid} 条无效记录，请检查准入凭据。</p>}
            {inventory?.items.length === 0 && <p>暂无已准入批次。请先用 CLI 执行 <code>admit-mu</code> 并独立保存指纹，或切换到合成演示。</p>}
            {!!inventory?.items.length && <>
              <label>数据来源与口径<select value={batchId} onChange={e => { setBatchId(e.target.value); setPin(""); }}>
                <option value="">选择批次（{inventory.items.length}）</option>
                {inventory.items.map(item => <option key={item.admission_sha256} value={item.admission_sha256}>
                  {item.end} · {item.corporate_actions === "raw" ? "原价" : "总收益"} · {item.admission_sha256.slice(0, 10)} · {item.source}
                </option>)}
              </select></label>
              {batch && <>
                <p>{batch.start} — {batch.end} · {batch.sessions} 日<br />
                  来源 {batch.source}<br />整批分红 {batch.dividends} 次 · 拆股 {batch.splits} 次</p>
                <p>{batch.corporate_actions === "raw" ? "原价信号 · 窗口内有公司行动时将阻断。" :
                  "总收益指数信号 · 原价成交与估值，按时点处理分红和拆股。"}</p>
                <label>可信准入 SHA-256<input value={pin} onChange={e => setPin(e.target.value)}
                  placeholder="粘贴独立保存的 64 位指纹" autoComplete="off" spellCheck={false} required /></label>
                {pin && <p className={verified ? "positive" : "cal-warning"}>{verified ? "指纹匹配，运行时将复验证据。" : "指纹与所选批次不匹配。"}</p>}
              </>}
            </>}
            {!batch && <p>只读取本机准入记录。运行时重新核验三个证据文件与整批行情。</p>}
          </>}
        </section>
        <section className="panel">
          <div className="panel-heading"><h3>滚动验证与独立保留期</h3></div>
          {fields(windows, !demo)}
          <label>训练期选参目标<select name="objective" defaultValue="sharpe">
            <option value="sharpe">Sharpe 比率</option><option value="total_return">累计净收益</option>
          </select></label>
          <p>从末日向前取样，预热 249 日，至少留出两折验证。每折从空仓开始。</p>
        </section>
        <section className="panel">
          <div className="panel-heading"><h3>趋势规则与模拟成本</h3></div>
          {fields(policy)}
          <details><summary>资金、手续费与滑点</summary>{fields(costs)}</details>
        </section>
      </fieldset>
      <div className="cal-action">
        <span>仅验证价格规则，不含时点财务筛选。查看保留期后调参需另留新样本。</span>
        <button className="primary-button" disabled={busy || (!demo && !verified)}>
          <Play size={14} />{busy ? "校准中…" : demo ? "运行合成校准" : "运行正式校准"}
        </button>
      </div>
    </form>
    {error && <div role="alert" className="alert-error">{error}</div>}
    {busy && <p role="status">正在逐折选参并评估独立保留期，请稍候…</p>}
    {run && <CalibrationResults run={run} />}
  </>;
}

export default function Calibration() {
  const [demo, setDemo] = useState(false);
  return <section className="page-wrap calibration">
    <div className="page-heading">
      <div><div className="eyebrow">US:MU · USD</div><h1>单股校准</h1>
        <p>比较三种减仓规则、均线、动量、买入持有和固定权重基准。</p></div>
      <div className="market-tabs">
        {["正式研究", "合成演示"].map((label, index) =>
          <button key={label} aria-pressed={demo === !!index} className={demo === !!index ? "selected" : ""}
            onClick={() => setDemo(!!index)}>{label}</button>)}
      </div>
    </div>
    <Workspace key={String(demo)} demo={demo} />
  </section>;
}
