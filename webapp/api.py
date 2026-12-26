"""Local-only API for the Stock Research Lab web console.

Research is offline by default. Only an explicitly enabled single-stock request can
fetch public market data. No broker connections, orders or database writes.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import market_data
import portfolio
import portfolio_evaluation
import portfolio_evaluation_report
import research_data as pit
import strategies
import stock_analysis
from analysis_signals import DEFAULTS
from webapp.calibration import router as calibration_router
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, StrictFloat, StrictInt, StrictStr

ROOT = Path(__file__).resolve().parents[1]
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()

app = FastAPI(
    title="Stock Research Lab API",
    version=VERSION,
    description="Local-only research API. No broker order endpoints are exposed.",
)

app.include_router(calibration_router)


class AnalysisRequest(BaseModel, extra="forbid"):
    symbol: StrictStr = Field(..., max_length=24)
    mode: Literal["local", "online", "demo"] = "local"
    source: StrictStr | None = None
    current_weight_pct: StrictStr | StrictInt | StrictFloat | None = None
    max_weight_pct: StrictStr | StrictInt | StrictFloat | None = None
    facts: dict[str, Any] | None = None
    scope: Literal["full_review", "price_only"] = "full_review"
    reduce_mode: Literal["legacy_half", "transition_once", "fixed_target"] = "legacy_half"
    reduce_exposure: StrictStr = "0.5"
    reduce_target_exposure: StrictStr = "0.5"
    rsi_period: StrictInt = 14
    rsi_max: StrictStr = "75"


def _quotes_enabled():
    return os.getenv("STOCKLAB_WEB_QUOTES") == "1"


@app.post("/api/analysis")
def stock_report(payload: AnalysisRequest, request: Request):
    if payload.mode == "online":
        # Browser opt-in also requires a same-origin custom header. No CORS or credentials in JSON.
        origin = request.headers.get("origin")
        if (not _quotes_enabled() or request.headers.get("x-stocklab-quotes") != "once"
                or request.url.hostname not in {"localhost", "127.0.0.1", "::1"}
                or (origin and origin != str(request.base_url).rstrip("/"))):
            raise HTTPException(status_code=403, detail="本机服务未授权本次联网查询")
    try:
        return stock_analysis.analyze(
            ROOT / "data" / "research.sqlite3", payload.symbol, mode=payload.mode,
            source=payload.source, facts=payload.facts, scope=payload.scope,
            reduce_mode=payload.reduce_mode, reduce_exposure=payload.reduce_exposure,
            reduce_target_exposure=payload.reduce_target_exposure, rsi_period=payload.rsi_period,
            rsi_max=payload.rsi_max,
            current_weight_pct=payload.current_weight_pct, max_weight_pct=payload.max_weight_pct,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except (TypeError, KeyError, ArithmeticError, OSError):
        raise HTTPException(status_code=422, detail="无法校验单股输入或数据源响应") from None


class EvaluationRequest(BaseModel):
    snapshot: dict[str, Any] = Field(..., description="Frozen point-in-time portfolio snapshot")
    config: dict[str, Any] = Field(..., description="Strategy evaluation configuration")


class ReportRequest(BaseModel):
    evaluation: dict[str, Any] = Field(..., description="Hash-verified strategy evaluation result")


STRATEGY_CATALOG = [
    {
        "name": "fixed_weight",
        "label": "固定权重",
        "description": "按组合基础权重定期再平衡，不使用择时信号。",
        "parameters": [],
        "defaults": {},
    },
    {
        "name": "sma",
        "label": "单均线",
        "description": "价格收益指数高于指定窗口均线时保留基础权重。",
        "parameters": [{"name": "lookback", "label": "回看窗口", "type": "integer", "minimum": 2, "maximum": 250, "default": 20}],
        "defaults": DEFAULTS["sma"],
    },
    {
        "name": "dual_sma",
        "label": "双均线",
        "description": "短均线高于长均线时保留基础权重。",
        "parameters": [
            {"name": "fast", "label": "短均线窗口", "type": "integer", "minimum": 1, "maximum": 249, "default": 5},
            {"name": "slow", "label": "长均线窗口", "type": "integer", "minimum": 2, "maximum": 250, "default": 20},
        ],
        "defaults": DEFAULTS["dual_sma"],
    },
    {
        "name": "momentum",
        "label": "动量",
        "description": "当前收益指数高于 lookback 个交易日前时保留基础权重。",
        "parameters": [{"name": "lookback", "label": "动量窗口", "type": "integer", "minimum": 1, "maximum": 250, "default": 20}],
        "defaults": DEFAULTS["momentum"],
    },
]


def _load_example(name: str) -> dict[str, Any]:
    path = (ROOT / "examples" / name).resolve()
    examples = (ROOT / "examples").resolve()
    if examples not in path.parents or not path.is_file():
        raise ValueError("内置演示文件不存在")
    return json.loads(path.read_text(encoding="utf-8"))


def _synthetic_schedule(instrument: dict[str, Any], start: str, end: str):
    """Create weekday-only timestamps for bundled synthetic fixtures, never live data."""
    market = instrument["market"]
    zone = ZoneInfo("Asia/Shanghai" if market == "CN" else "America/New_York")
    close_time = time(15, 0) if market == "CN" else time(16, 0)
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    sessions = []
    day = first
    while day <= last:
        if day.weekday() < 5:
            close = datetime.combine(day, close_time, tzinfo=zone).astimezone(timezone.utc)
            decision = close + market_data.CLOSE_BUFFER
            sessions.append({
                "day": day.isoformat(),
                "close_at": close.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                "decision_at": decision.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            })
        day += timedelta(days=1)
    return sessions, "Synthetic weekday calendar (demo only; not an exchange calendar)"


def _demo_inputs() -> tuple[dict[str, Any], dict[str, Any]]:
    dataset = _load_example("portfolio-synthetic.json")
    plan = _load_example("portfolio-strategies-synthetic.json")
    config = _load_example("strategy-evaluation-synthetic.json")
    snapshot = portfolio.freeze(dataset, plan, schedule=_synthetic_schedule)
    return snapshot, config


def _evaluate(snapshot_data: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    # open_snapshot performs the canonical schema and SHA-256 checks used by the CLI.
    with tempfile.TemporaryDirectory(prefix="stocklab-web-") as directory:
        snapshot_path = Path(directory) / "snapshot.json"
        snapshot_path.write_text(
            json.dumps(snapshot_data, ensure_ascii=False, allow_nan=False), encoding="utf-8"
        )
        snapshot = portfolio.open_snapshot(snapshot_path)
    return portfolio_evaluation.evaluate(snapshot, config)


def _verified_report(evaluation: dict[str, Any]) -> str:
    required = ("schema_version", "snapshot_sha256", "engine", "config", "sources", "books", "evaluation_sha256")
    pit.fields(evaluation, required)
    body = {key: value for key, value in evaluation.items() if key != "evaluation_sha256"}
    if type(body["schema_version"]) is not int or body["schema_version"] != portfolio_evaluation.SCHEMA:
        raise ValueError("策略评估结果版本无效")
    if pit.fingerprint(body) != evaluation["evaluation_sha256"]:
        raise ValueError("策略评估结果 SHA-256 不匹配")
    return portfolio_evaluation_report.render(evaluation)


@app.get("/api/health")
def health():
    return {"status": "ok", "version": VERSION, "mode": "local-only", "broker_order_api": False}


@app.get("/api/overview")
def overview():
    data_dir = ROOT / "data"
    return {
        "version": VERSION,
        "runtime": "local Python",
        "research_database": "present" if (data_dir / "research.sqlite3").is_file() else "not_initialized",
        "paper_ledger": "present" if (data_dir / "paper.sqlite3").is_file() else "not_initialized",
        "research_engine": "available",
        "strategy_evaluation": "available",
        "broker_writes": False,
        "market_data_network_access": _quotes_enabled(),
    }


@app.get("/api/strategies")
def list_strategies():
    registry = strategies.StrategyRegistry()
    items = []
    for item in STRATEGY_CATALOG:
        instance = registry.create({"name": item["name"], "params": item["defaults"]})
        items.append({**item, "history_length": instance.history_length})
    return {"items": items}


@app.get("/api/demo/inputs")
def demo_inputs():
    """Return bundled synthetic inputs so users can inspect or reuse the demo."""
    try:
        snapshot, config = _demo_inputs()
        return {"snapshot": snapshot, "config": config, "data_kind": "synthetic"}
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/demo/evaluation")
def demo_evaluation():
    """Run the bundled synthetic strategy-evaluation example without network or DB writes."""
    try:
        snapshot, config = _demo_inputs()
        return _evaluate(snapshot, config)
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/evaluations")
def run_evaluation(request: EvaluationRequest):
    try:
        return _evaluate(request.snapshot, request.config)
    except (ValueError, KeyError, TypeError, ArithmeticError, OSError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/evaluations/report", response_class=HTMLResponse)
def evaluation_report(request: ReportRequest):
    try:
        return HTMLResponse(_verified_report(request.evaluation))
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# Serve the compiled SPA when present. During development Vite proxies /api to this app.
DIST = ROOT / "frontend" / "dist"
if DIST.is_dir():
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=str(DIST), html=True), name="frontend")
else:
    @app.get("/")
    def root():
        return {
            "name": "Stock Research Lab Web Console",
            "docs": "/docs",
            "frontend": "Run the Vite dev server or build frontend/dist to enable the web UI.",
        }
