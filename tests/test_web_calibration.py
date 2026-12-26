"""Local web adapter tests. No market prices, credentials or broker connections."""
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import research_data as pit
import stocklab
from web_calibration_fixture import seed

try:
    import exchange_calendars
    from fastapi.testclient import TestClient
    from webapp.api import app
except ImportError:
    TestClient = None


@unittest.skipIf(TestClient is None, "install web and calendar dependencies")
class CalibrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "test.db"
        env = patch.dict(os.environ, STOCKLAB_CALIBRATION_DB=str(self.db))
        env.start()
        self.addCleanup(env.stop)
        self.client = TestClient(app)

    def inventory(self):
        response = self.client.get("/api/calibration/admissions")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn(str(self.root), response.text)
        return response.json()

    def run_web(self, payload, status=422):
        response = self.client.post("/api/calibration/run", json=payload)
        self.assertEqual(response.status_code, status, response.text[:200])
        self.assertNotIn(str(self.root), response.text)
        if status != 200:
            self.assertEqual(set(response.json()), {"detail"})
        return response.json()

    def formal(self):
        key = seed(self.db)["total-return"]
        return dict(mode="formal", source="fixture-total-return", admission=key,
                    corporate_actions="total-return", test_sessions=90, train_sessions=60,
                    objective="total_return", rsi_period=7, fixed_target_exposure="0.25")

    def test_missing_or_ordinary_database_and_invalid_receipt(self):
        empty = {"items": [], "invalid": 0}
        self.assertEqual(self.inventory(), empty)
        self.assertFalse(self.db.exists())
        with closing(stocklab.connect(self.db)):
            self.assertEqual(self.inventory(), empty)
        self.formal()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE research_admissions SET receipt='{' WHERE receipt LIKE '%fixture-raw%'")
        result = self.inventory()
        self.assertEqual(result["invalid"], 1)
        self.assertEqual(len(result["items"]), 1)

    def test_synthetic_never_opens_database_or_accepts_formal_fields(self):
        demo = {"mode": "synthetic", "lookback_sessions": 543}
        with patch("webapp.calibration.research_db", side_effect=AssertionError), \
                patch("research_admission.load", side_effect=AssertionError):
            for extra in [dict(source="foo"), dict(admission="0"*64), dict(corporate_actions="raw"),
                          dict(corporate_actions="total-return"), dict(db="db"), dict(prices=[]),
                          dict(symbol="MU"), dict(submit=True), dict(test_sessions=True),
                          dict(rsi_period=250), dict(fee_bps="NaN"), dict(max_exposure="1.1"),
                          dict(lookback_sessions=542), dict(objective="foo"), dict(holdout_sessions=1)]:
                with self.subTest(extra=extra):
                    self.run_web(demo | extra)
            result = self.run_web(demo, 200)
        self.assertFalse(self.db.exists())
        self.assertTrue(result["report"]["input"]["synthetic"])
        self.assertIsNone(result["report"]["input"]["admission"]["admission_sha256"])
        for fmt in ("markdown", "html"):
            self.assertIn("SYNTHETIC", result[fmt])

    def test_inventory_and_formal_cli_parity(self):
        payload = self.formal()
        before = self.db.read_bytes()
        items = self.inventory()["items"]
        self.assertEqual(len(items), 2)
        item = next(i for i in items if i["admission_sha256"] == payload["admission"])
        self.assertEqual((item["sessions"], item["dividends"], item["splits"]), (800, 6, 1))
        result = self.run_web(payload, 200)
        self.assertEqual(self.db.read_bytes(), before)
        report = result["report"]
        self.assertFalse(report["executable"])
        self.assertFalse(report["input"]["synthetic"])
        self.assertEqual(report["input"]["admission"]["window_events"], 7)
        self.assertEqual(report["input"]["signal_basis"], "pit_total_return_index")
        self.assertEqual(report["report_sha256"], pit.fingerprint(
            {k: v for k, v in report.items() if k != "report_sha256"}))
        args = ["--db", str(self.db), "calibrate", "MU"]
        for key, value in payload.items():
            if key != "mode":
                args.extend(["--" + key.replace("_", "-"), str(value)])
        for name in ("snapshot-output", "output", "report", "html-report"):
            args.extend(["--" + name, str(self.root / name)])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(stocklab.main(args), 0)
        self.assertEqual(report, json.loads((self.root / "output").read_text()))
        for fmt, name in (("markdown", "report"), ("html", "html-report")):
            self.assertIn(payload["admission"], result[fmt])
            self.assertEqual(result[fmt], (self.root / name).read_text())

    def test_raw_with_earlier_dividends_uses_only_the_clean_trailing_window(self):
        key = seed(self.db, clean_raw_suffix=True)["raw"]
        payload = dict(mode="formal", source="fixture-raw", admission=key, corporate_actions="raw",
                       train_sessions=60, test_sessions=90)
        result = self.run_web(payload, 200)["report"]
        self.assertEqual(result["input"]["signal_basis"], "raw_close")
        self.assertEqual(result["input"]["sessions"], 756)
        self.assertEqual(result["input"]["admission"]["window_events"], 0)
        self.assertIn("公司行动", self.run_web(payload | {"lookback_sessions": 800})["detail"])

    def test_recheck_files_entire_batch_and_policy_before_evaluation(self):
        payload = self.formal()
        raw = next(i for i in self.inventory()["items"] if i["corporate_actions"] == "raw")
        with patch("portfolio_evaluation.evaluate", side_effect=AssertionError):
            for changes in (dict(source="other"), dict(admission="0"*64), dict(admission=None),
                            dict(corporate_actions="raw"), dict(lookback_sessions=755),
                            dict(lookback_sessions=801), dict(source="synthetic"), dict(csv="x")):
                self.run_web(payload | changes)
            blocked = self.run_web(payload | dict(source=raw["source"], corporate_actions="raw",
                                                  admission=raw["admission_sha256"]))
            self.assertIn("公司行动", blocked["detail"])
            for suffix in (".csv", ".csv.manifest.json", "-events.csv"):
                path = self.root / ("fixture-total-return" + suffix)
                old = path.read_bytes()
                path.write_bytes(old + b"\n")
                self.run_web(payload)
                path.write_bytes(old)
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute("UPDATE bars SET close='9' WHERE day=(SELECT min(day) FROM bars)")
            self.assertIn("SQLite", self.run_web(payload)["detail"])
