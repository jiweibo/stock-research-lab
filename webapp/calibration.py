"""Read-only adapter for the MU calibration engine. No client file paths or prices."""
import csv
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Literal

from fastapi import APIRouter, Body, HTTPException, Response
from pydantic import BaseModel, Field, StrictInt, StrictStr

import research_admission as gate
import research_data as pit
import single_stock_calibration as engine

router = APIRouter(prefix="/api/calibration")
DEFAULT_DB = Path(__file__).resolve().parents[1] / "data" / "research.sqlite3"


def research_db():
    configured = os.getenv("STOCKLAB_CALIBRATION_DB")
    if not configured:
        return DEFAULT_DB
    db = Path(configured)
    if not db.is_absolute():
        raise HTTPException(422, "STOCKLAB_CALIBRATION_DB 需要使用绝对路径。")
    return db


def _summary(key, raw):
    # Inventory checks the receipt only. compute() always rechecks all three files and bars.
    record = json.loads(raw)
    validation = record["validation"]
    mode = record.get("corporate_actions", "raw")
    counts = [validation[field] for field in ("rows", "dividend_events", "split_events")]
    if (any(type(count) is not int or count < 0 for count in counts)
            or record["schema_version"] != 1 or record["mode"] != "formal"
            or record["basis"] != "raw" or record["source"] == "synthetic"
            or mode not in ("raw", "total-return") or validation["status"] != "PASS"
            or validation["symbol"] != "US:MU" or validation["warnings"]
            or pit.fingerprint(record) != key or pit.canonical(record) != raw):
        raise ValueError("invalid receipt")
    return {
        "admission_sha256": key, "source": pit.token(record["source"]), "corporate_actions": mode,
        "start": pit.day(validation["start_date"]), "end": pit.day(validation["end_date"]),
        "sessions": validation["rows"], "dividends": validation["dividend_events"],
        "splits": validation["split_events"],
    }


@router.get("/admissions")
def admissions(response: Response):
    response.headers["Cache-Control"] = "no-store"
    db = research_db()
    items, invalid = [], 0
    try:
        if db.is_file():
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                "AND name='research_admissions'").fetchone():
                    for key, raw in conn.execute("SELECT admission_sha256, receipt FROM research_admissions"):
                        try:
                            items.append(_summary(key, raw))
                        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
                            invalid += 1
    except (sqlite3.Error, OSError, RuntimeError):
        raise HTTPException(422, "无法只读打开研究库，请检查数据库及准入表。") from None
    items.sort(key=lambda item: (item["end"], item["admission_sha256"]), reverse=True)
    return {"items": items, "invalid": invalid}


Amount = Annotated[StrictStr, Field(pattern=r"^[0-9]{1,13}(\.[0-9]{1,12})?$")]


class Settings(BaseModel, extra="forbid"):
    lookback_sessions: StrictInt = Field(engine.DEFAULT_LOOKBACK, ge=2, le=3500)
    train_sessions: StrictInt = Field(engine.DEFAULT_TRAIN, ge=2, le=1000)
    test_sessions: StrictInt = Field(engine.DEFAULT_TEST, ge=2, le=250)
    holdout_sessions: StrictInt = Field(engine.DEFAULT_HOLDOUT, ge=2, le=1000)
    objective: Literal["sharpe", "total_return"] = "sharpe"
    rsi_period: StrictInt = Field(14, ge=2, lt=engine.COMBINED_HISTORY)
    rsi_max: Amount = "75"
    max_exposure: Amount = "1"
    legacy_reduce_factor: Amount = "0.5"
    transition_reduce_factor: Amount = "0.5"
    fixed_target_exposure: Amount = "0.5"
    capital: Amount = "100000"
    fee_bps: Amount = "5"
    sell_fee_bps: Amount = "0"
    min_fee: Amount = "0"
    slippage_bps: Amount = "5"


class Formal(Settings):
    mode: Literal["formal"]
    admission: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    source: StrictStr = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    corporate_actions: Literal["raw", "total-return"]


class Synthetic(Settings):
    mode: Literal["synthetic"]


@router.post("/run")
def run(payload: Annotated[Formal | Synthetic, Body(discriminator="mode")], response: Response):
    response.headers["Cache-Control"] = "no-store"
    options = payload.model_dump(exclude={"mode"})
    demo = isinstance(payload, Synthetic)
    if demo:
        options.update(source=None, admission=None, corporate_actions="raw")
    args = SimpleNamespace(symbol="US:MU", synthetic=demo, db=None if demo else research_db(),
                           holdout_start=None, **options)
    try:
        _, report = engine.compute(args)
        # Render exactly this run. Never re-accept a browser's claimed formal results.
        return {"report": report, "markdown": engine.render_markdown(report),
                "html": engine.render_html(report)}
    except gate.Blocked as exc:
        raise HTTPException(422, str(exc)) from None
    except (sqlite3.Error, OSError, csv.Error, ArithmeticError, LookupError, TypeError,
            AttributeError, RecursionError):
        raise HTTPException(422, "无法核验行情或证据文件，请检查原文件和准入库。") from None
    except ValueError as exc:
        # Do not echo arbitrary parser diagnostics from local evidence.
        if "requirements-calendar.txt" in str(exc):
            raise HTTPException(422, "正式校准需要安装 requirements-calendar.txt。") from None
        if str(exc).startswith(("校准窗口", "按 Sharpe", "US ", "--", "rsi_", "max_exposure",
                                "reduce_", "SQLite 行情", "来源、证据文件", "准入记录指纹")):
            raise HTTPException(422, str(exc)) from None
        raise HTTPException(422, "校准失败，请核对参数、来源、准入指纹和公司行动证据。") from None
