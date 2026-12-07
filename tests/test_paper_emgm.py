import copy
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import paper_emgm


ROOT = Path(__file__).resolve().parents[1]
JOURNAL = ROOT / "examples/oms-cn-synthetic.json"
CAPTURE = ROOT / "examples/emgm-paper-normalized-synthetic.json"


class EmgmTests(unittest.TestCase):
    def setUp(self):
        self.journal = json.loads(JOURNAL.read_bytes())
        self.capture = json.loads(CAPTURE.read_bytes())

    def compare(self):
        return paper_emgm.compare(self.journal, self.capture)

    def assert_finding(self, status, code):
        r = self.compare()
        self.assertEqual(r["status"], status)
        self.assertIn(code, {f["code"] for f in r["findings"]})

    def test_complete_synthetic_match_and_no_mutation(self):
        before = copy.deepcopy((self.journal, self.capture))
        r = self.compare()
        self.assertEqual(r["status"], "MATCHED_OFFLINE")
        self.assertFalse(r["broker_session_verified"])
        self.assertEqual((self.journal, self.capture), before)
        self.assertEqual(r["observed_execution_count"], 1)

    def test_duplicate_callbacks_are_idempotent(self):
        for bucket in ("orders", "executions", "fees"):
            self.capture[bucket] *= 2
        self.assertEqual(self.compare()["status"], "MATCHED_OFFLINE")

    def test_conflicting_execution_never_selects_a_winner(self):
        self.capture["executions"].append(dict(self.capture["executions"][0], volume=99))
        self.assert_finding("INCOMPLETE", "CONFLICTING_EXECUTION_ROWS")
        self.assertEqual(self.compare()["observed_execution_count"], 0)

    def test_trade_and_fee_identity_exact_not_interchangeable(self):
        self.capture["fees"][0]["exec_id"] = "cb.2"
        self.assert_finding("INCOMPLETE", "FEE_WITHOUT_OBSERVED_EXECUTION")
        self.assert_finding("INCOMPLETE", "MISSING_FEE")

    def test_same_day_buy_does_not_increase_sellable(self):
        self.capture["sellable"]["rows"][0]["volume"] = 200
        self.assert_finding("MISMATCH", "SELLABLE_MISMATCH")
        self.capture["positions"][0]["volume"] = 199
        self.assert_finding("MISMATCH", "POSITIONS_MISMATCH")

    def test_no_cash_or_sellable_basis_substitution(self):
        self.capture["cash"]["basis"] = "gm_available"
        self.capture["sellable"]["basis"] = "gm_available_now"
        self.assert_finding("INCOMPLETE", "CASH_BASIS_UNPROVEN")
        self.assert_finding("INCOMPLETE", "SELLABLE_BASIS_UNPROVEN")

    def test_coverage_needed_even_when_values_match(self):
        self.capture["coverage"]["positions"]["through"] = "2026-09-30T01:30:07Z"
        self.capture["coverage"]["positions"]["since"] = "2026-09-30T01:30:07Z"
        self.assertEqual(self.compare()["findings"], [{"code": "COVERAGE_INCOMPLETE", "key": "positions"}])
        self.assertEqual(self.compare()["status"], "INCOMPLETE")

    def test_gap_never_matches_even_when_values_match(self):
        self.capture["link_gap"] = True
        self.assert_finding("INCOMPLETE", "LINK_GAP_UNRESOLVED")

    def test_observer_does_not_release_oms_interlock(self):
        self.journal["events"].extend([
            {"type": "link", "at": "2026-09-30T01:30:07Z", "connected": False},
            {"type": "link", "at": "2026-09-30T01:30:07Z", "connected": True}])
        r = self.compare()
        self.assertEqual(r["status"], "MATCHED_OFFLINE")
        self.assertTrue(r["local_oms_interlock"])

    def test_placeholder_ids_and_cancel_reject_are_not_fills(self):
        self.capture["executions"][0]["exec_type"] = 19
        self.assert_finding("INCOMPLETE", "CANCEL_REJECTION_NEEDS_REVIEW")
        self.capture["executions"][0].update(exec_type=15, exec_id="")
        self.assert_finding("INCOMPLETE", "MISSING_EXECUTION_IDENTITY")
        self.capture["orders"][0]["status"] = 10
        self.assert_finding("INCOMPLETE", "UNSUPPORTED_OR_PENDING_ORDER_STATUS")

    def test_scope_refuses_live_or_unverified_date(self):
        self.capture["environment"] = "live"
        with self.assertRaisesRegex(ValueError, "synthetic or paper"):
            self.compare()
        self.capture["environment"] = "paper"
        self.capture["as_of"] = "2026-09-30T16:00:00Z"
        with self.assertRaisesRegex(ValueError, "Shanghai"):
            self.compare()
        self.capture["as_of"] = "2026-09-30T01:30:08Z"
        self.capture["account_alias"] = "wrong"
        with self.assertRaisesRegex(ValueError, "alias or session"):
            self.compare()

    def test_split_execution_same_order_and_zero_fill_cancel(self):
        base = self.journal["events"]
        base[3]["qty"] = 40
        base[4]["amount"] = "2"
        base[4:4] = [dict(base[3], qty=60, execution_id="cb.2", family="cb2")]
        base[6:6] = [dict(base[5], amount="3", execution_id="cb.2")]
        # A separate order was accepted and canceled without a fill.
        base.extend([
            dict(base[1], order_id="empty", at="2026-09-30T01:30:06Z"),
            dict(base[2], order_id="empty", at="2026-09-30T01:30:07Z"),
            dict(base[7], order_id="empty", at="2026-09-30T01:30:07Z", status="CANCELED", filled_qty=0),
        ])
        x = self.capture["executions"][0]
        x["volume"] = 40
        self.capture["executions"].insert(0, dict(x, exec_id="cb.2", volume=60))
        self.capture["fees"][0]["amount"] = "2"
        self.capture["fees"].append({"exec_id": "cb.2", "currency": "CNY", "amount": "3"})
        self.capture["orders"].append(dict(self.capture["orders"][0], status=5, order_id="counter-002", filled_volume=0))
        self.capture["order_links"]["empty"] = "counter-002"
        r = self.compare()
        self.assertEqual(r["status"], "MATCHED_OFFLINE")
        self.assertEqual(r["observed_execution_count"], 2)

    def test_cli_exit_codes_and_unmodified_files(self):
        cli = [sys.executable, "-S", str(ROOT / "stocklab.py")]
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            local = d / "capture.json"
            cmd = cli + ["--db", str(d / "must-not-exist.db"), "paper-observe", "emgm",
                         str(JOURNAL), str(local), "--require-match"]
            for state, rc in (("complete", 0), ("partial", 2), ("invalid", 1)):
                self.capture["coverage"]["fees"]["state"] = state
                data = json.dumps(self.capture).encode()
                local.write_bytes(data)
                result = subprocess.run(cmd, cwd=d, capture_output=True)
                self.assertEqual(result.returncode, rc, result.stderr)
                if rc != 1:
                    self.assertEqual(json.loads(result.stdout)["input_sha256"]["capture"],
                                     hashlib.sha256(data).hexdigest())
                self.assertEqual(local.read_bytes(), data)
                self.assertEqual(list(d.iterdir()), [local])


class SdkExportTests(unittest.TestCase):
    def setUp(self):
        self.path = ROOT / "examples/emgm-sdk-export-synthetic.json"
        self.raw = json.loads(self.path.read_bytes(), parse_float=Decimal)
        self.digest = hashlib.sha256(self.path.read_bytes()).hexdigest()

    def normalize(self):
        return paper_emgm.normalize_sdk_export(self.raw, self.digest)

    def test_partial_query_bundle_does_not_coerce_money_or_sellable(self):
        original = copy.deepcopy(self.raw)
        result = self.normalize()
        self.assertEqual(self.raw, original)
        self.assertEqual(result["sdk_export_sha256"], self.digest)
        self.assertNotIn("synthetic-sdk-id", json.dumps(result))
        self.assertEqual(result["fees"], [])
        self.assertIsNone(result["sellable"])
        self.assertEqual(result["cash"]["basis"], "sdk_available")
        self.assertEqual(result["coverage"]["positions"]["through"], "2026-09-30T01:30:10Z")
        self.assertEqual(result["as_of"], "2026-09-30T01:30:11Z")
        self.assertEqual(result["executions"][0]["price"], "10.0")

    def test_cross_account_in_any_channel_fails_closed(self):
        self.raw["queries"]["positions"]["data"][0]["account_id"] = "other"
        with self.assertRaisesRegex(ValueError, "account identity"):
            self.normalize()

    def test_blank_account_id_fails_closed_even_in_execution(self):
        self.raw["queries"]["executions"]["data"][0]["account_id"] = ""
        with self.assertRaisesRegex(ValueError, "account identity"):
            self.normalize()

    def test_float_artifact_is_not_silently_rounded(self):
        self.raw["queries"]["executions"]["data"][0]["price"] = Decimal("10.00000034332")
        with self.assertRaisesRegex(ValueError, "money precision"):
            self.normalize()

    def test_mixed_shanghai_dates_rejected(self):
        self.raw["queries"]["cash"]["received_at"] = "2026-09-30T16:00:00Z"
        with self.assertRaisesRegex(ValueError, "Shanghai date"):
            self.normalize()

    def test_conversion_cannot_be_promoted_to_complete(self):
        result = self.normalize()
        result["coverage"]["cash"]["state"] = "complete"
        with self.assertRaisesRegex(ValueError, "cannot assert complete"):
            paper_emgm.compare(json.loads(JOURNAL.read_bytes()), result)

    def test_export_cli_then_readonly_reconcile(self):
        cli = [sys.executable, "-S", str(ROOT / "stocklab.py")]
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "capture.json"
            run = subprocess.run(cli + ["paper-collect", "emgm-file", str(self.path)],
                                 check=True, cwd=tmp, capture_output=True)
            capture.write_bytes(run.stdout)
            observe = subprocess.run(cli + ["paper-observe", "emgm", str(JOURNAL), str(capture),
                                           "--require-match"], cwd=tmp, capture_output=True)
            self.assertEqual(observe.returncode, 2, observe.stderr)
            report = json.loads(observe.stdout)
            self.assertEqual(report["sdk_export_sha256"], self.digest)
            self.assertFalse(report["broker_session_verified"])
            self.assertEqual(report["observed_execution_count"], 1)
            self.assertEqual(list(Path(tmp).iterdir()), [capture])
