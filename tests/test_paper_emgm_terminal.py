from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import paper_emgm_terminal as terminal


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/emgm-sdk-export-synthetic.json"
JOURNAL = ROOT / "examples/oms-cn-synthetic.json"
ACCOUNT = "synthetic-sdk-id"


class FakeQueries:
    def __init__(self):
        self.data = json.loads(EXAMPLE.read_bytes())["queries"]
        self.calls = []

    def get_orders(self):
        self.calls.append(("orders", None))
        return self.data["orders"]["data"]

    def get_execution_reports(self):
        self.calls.append(("executions", None))
        return self.data["executions"]["data"]

    def get_position(self, *, account_id):
        self.calls.append(("positions", account_id))
        return self.data["positions"]["data"]

    def get_cash(self, *, account_id):
        self.calls.append(("cash", account_id))
        return self.data["cash"]["data"]


class TerminalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.output = self.folder / "capture.json"
        self.settings = {"confirmation": terminal.CONFIRMATION, "account_id": ACCOUNT,
                         "account_alias": "SYNTH-CN", "output": str(self.output),
                         "order_links": {"b": "counter-001"}}
        self.context = SimpleNamespace(mode=1)
        self.account = SimpleNamespace(id=ACCOUNT, status={"state": 3})
        self.context.account = lambda: self.account
        self.api = FakeQueries()
        start = datetime(2026, 9, 30, 1, 30, 7, tzinfo=timezone.utc)
        self.stamps = iter(start + timedelta(seconds=i) for i in range(5))

    def collect(self):
        return terminal.collect(self.context, self.api, self.settings, now=lambda: next(self.stamps))

    def test_sdk_queries_then_offline_cli(self):
        self.api.data["orders"]["data"][0]["account_name"] = "do-not-copy"
        self.api.data["executions"]["data"][0]["created_at"] = datetime(
            2026, 9, 30, 1, 30, 4, tzinfo=timezone.utc)
        self.api.data["cash"]["data"]["available"] = 8995.00000034332
        self.assertEqual(self.collect(), self.output)
        self.assertEqual(self.api.calls, [("orders", None), ("executions", None),
                                         ("positions", ACCOUNT), ("cash", ACCOUNT)])
        raw = self.output.read_text()
        self.assertNotIn("do-not-copy", raw)
        self.assertIn("2026-09-30T01:30:04+00:00", raw)
        self.assertNotIn("commission", raw)
        if os.name == "posix":
            self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        cli = [sys.executable, "-S", str(ROOT / "stocklab.py")]
        converted = subprocess.run(cli + ["paper-collect", "emgm-file", str(self.output)],
                                   cwd=self.folder, check=True, capture_output=True)
        result = json.loads(converted.stdout)
        self.assertNotIn(ACCOUNT, converted.stdout.decode())
        self.assertEqual(result["cash"]["amount"], "8995.00000034332")
        self.assertEqual(result["coverage"]["positions"]["through"], "2026-09-30T01:30:10Z")
        capture = self.folder / "normalized.json"
        capture.write_bytes(converted.stdout)
        observed = subprocess.run(cli + ["paper-observe", "emgm", str(JOURNAL), str(capture),
                                         "--require-match"], cwd=self.folder, capture_output=True)
        self.assertEqual(observed.returncode, 2, observed.stderr)
        report = json.loads(observed.stdout)
        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertFalse(report["broker_session_verified"])

    def test_preflight_blocks_wrong_binding_and_mode_before_queries(self):
        for member, value, error in (("id", "other-id", "default account"),
                                     ("status", {"state": 5}, "logged-in state")):
            old = getattr(self.account, member)
            setattr(self.account, member, value)
            with self.assertRaisesRegex(ValueError, error):
                self.collect()
            setattr(self.account, member, old)
            start = datetime(2026, 9, 30, 1, 30, 7, tzinfo=timezone.utc)
            self.stamps = iter([start])
        self.context.mode = 2
        with self.assertRaisesRegex(ValueError, "not in real-time"):
            self.collect()
        self.assertEqual(self.api.calls, [])
        self.assertFalse(self.output.exists())

    def test_confirmation_needed_before_queries(self):
        self.settings["confirmation"] = "yes"
        with self.assertRaisesRegex(ValueError, "confirmation required"):
            self.collect()
        self.assertEqual(self.api.calls, [])

    def test_rejects_mixed_or_missing_account_rows_no_partial_file(self):
        self.api.data["executions"]["data"][0]["account_id"] = ""
        with self.assertRaisesRegex(ValueError, "exact account ID"):
            self.collect()
        self.assertEqual(self.api.calls, [("orders", None), ("executions", None)])
        self.assertFalse(self.output.exists())

    def test_disconnect_during_capture_cannot_export(self):
        def disconnected():
            self.account.status = {"state": 5}
            return []
        self.api.get_orders = disconnected
        with self.assertRaisesRegex(ValueError, "logged-in state"):
            self.collect()
        self.assertFalse(self.output.exists())

    def test_midnight_or_regressing_clock_fails_closed(self):
        start = datetime(2026, 9, 30, 15, 59, 59, tzinfo=timezone.utc)
        for jump in (1, -1):
            self.stamps = iter([start, start + timedelta(seconds=jump)])
            with self.assertRaisesRegex(ValueError, "clock boundary"):
                self.collect()
        self.assertFalse(self.output.exists())

    def test_never_overwrite_existing_capture(self):
        self.output.write_text("keep")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.collect()
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.output.read_text(), "keep")

    def test_sdk_errors_do_not_reveal_vendor_details(self):
        def failed():
            raise RuntimeError("private SDK problem including account details")
        self.api.get_execution_reports = failed
        with self.assertRaisesRegex(ValueError, "^SDK query failed: executions$"):
            self.collect()
        self.assertFalse(self.output.exists())

    def test_strategy_entry_waits_for_expected_login_and_only_captures_once(self):
        source = ROOT / "examples/emgm_strategy_readonly.py"
        namespace = runpy.run_path(str(source))
        init, status = namespace["init"], namespace["on_account_status"]
        cfg = self.folder / "private.json"
        cfg.write_text(json.dumps(self.settings), encoding="utf-8")
        self.account.status = SimpleNamespace(state=5)
        module = SimpleNamespace(api=self.api)
        original_collect = terminal.collect
        with patch.dict(sys.modules, {"gm": module}), patch.object(terminal, "collect", side_effect=(
                lambda context, api, settings: original_collect(context, api, settings,
                                                                now=lambda: next(self.stamps)))), patch(
                    "builtins.print"), patch.object(sys, "path", list(sys.path)):
            init.__globals__.update(STOCKLAB_ROOT=str(ROOT), PRIVATE_CONFIG=str(cfg))
            init(self.context)
            self.assertEqual(self.api.calls, [])
            status(self.context, {"account_id": "other", "status": {"state": 3}})
            self.assertEqual(self.api.calls, [])
            self.account.status = SimpleNamespace(state=3)
            event = {"account_id": ACCOUNT, "status": {"state": 3}}
            status(self.context, event)
            status(self.context, event)
            self.assertEqual(len(self.api.calls), 4)
            self.assertTrue(self.output.exists())

    def test_price_policy_recovers_only_exact_float32_cent_encoding(self):
        from paper_emgm import sdk_price_decimal
        self.assertEqual(sdk_price_decimal(Decimal("5.579999923706055")), Decimal("5.58"))
        self.assertEqual(sdk_price_decimal(Decimal("10.00000034332")), Decimal("10.00000034332"))
        self.assertEqual(sdk_price_decimal(Decimal("100000.123456789")), Decimal("100000.123456789"))
