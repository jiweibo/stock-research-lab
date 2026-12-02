import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import paper_observe


ROOT = Path(__file__).resolve().parents[1]
JOURNAL = ROOT / "examples/oms-us-synthetic.json"
CAPTURE = ROOT / "examples/ibkr-paper-normalized-synthetic.json"


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


class PaperObserveTests(unittest.TestCase):
    def setUp(self):
        self.journal = load(JOURNAL)
        self.capture = load(CAPTURE)

    def report(self):
        return paper_observe.compare(self.journal, self.capture)

    def codes(self):
        return {f["code"] for f in self.report()["findings"]}

    def test_scoped_synthetic_capture_matches_without_certifying_paper(self):
        a, b = copy.deepcopy(self.journal), copy.deepcopy(self.capture)
        r = self.report()
        self.assertEqual(r["status"], "MATCHED_OFFLINE")
        self.assertEqual(r["local_execution_count"], 2)
        self.assertEqual(r["observed_order_count"], 1)
        self.assertFalse(r["broker_session_verified"])
        self.assertFalse(r["local_oms_interlock"])
        self.assertEqual(self.journal, a)
        self.assertEqual(self.capture, b)
        self.capture["environment"] = "paper"
        self.assertFalse(self.report()["broker_session_verified"])

    def test_wrong_account_and_live_input_rejected(self):
        self.capture["account_alias"] = "OTHER"
        with self.assertRaisesRegex(ValueError, "alias or session"):
            self.report()
        self.capture["environment"] = "live"
        with self.assertRaisesRegex(ValueError, "synthetic or paper"):
            self.report()

    def test_wrong_market_rejected(self):
        self.journal = load(ROOT / "examples/oms-cn-synthetic.json")
        with self.assertRaisesRegex(ValueError, "US stock"):
            self.report()

    def test_empty_open_order_list_is_not_evidence_of_cancellation(self):
        self.capture["completed_orders"] = []
        self.capture["coverage"]["completed_orders"].update(state="unavailable", since=None, through=None)
        r = self.report()
        self.assertEqual(r["status"], "INCOMPLETE")
        self.assertEqual(self.codes(),
                         {"COVERAGE_INCOMPLETE", "MISSING_ORDER", "EXECUTION_WITHOUT_OBSERVED_ORDER"})

    def test_no_guessing_from_symbol_or_client_order_id(self):
        self.capture["order_links"] = {}
        self.assertTrue({"UNLINKED_LOCAL_ORDER", "UNEXPECTED_ORDER", "EXECUTION_MISMATCH"} <= self.codes())

    def test_order_links_must_be_one_to_one(self):
        self.capture["order_links"]["other"] = "812345678"
        with self.assertRaisesRegex(ValueError, "one-to-one"):
            self.report()

    def test_conflicting_order_locations_do_not_match(self):
        self.capture["open_orders"] = [dict(self.capture["completed_orders"][0], status="Submitted")]
        self.assertIn("ORDER_IN_OPEN_AND_COMPLETED", self.codes())

    def test_inactive_callback_is_not_assumed_canceled_or_rejected(self):
        self.capture["completed_orders"][0]["status"] = "Inactive"
        self.assertEqual(self.codes(), {"UNSUPPORTED_OR_UNCERTAIN_STATUS", "ORDER_MISMATCH"})

    def test_duplicate_normalized_callbacks_are_idempotent(self):
        for k in ("completed_orders", "executions", "fees"):
            self.capture[k] += copy.deepcopy(self.capture[k])
        self.assertEqual(self.report()["status"], "MATCHED_OFFLINE")

    def test_conflicting_callback_does_not_override_first_record(self):
        self.capture["executions"].append(dict(self.capture["executions"][0], qty=21))
        self.assertEqual(self.codes(), {"CONFLICTING_EXECUTION_ROWS"})

    def test_wrong_price_direction_and_symbol_detected_by_exact_exec_id(self):
        self.capture["executions"][0].update(price="10", side="SELL", symbol="US:OTHER")
        self.assertEqual(self.report()["findings"], [
            {"code": "EXECUTION_MISMATCH", "key": "b.1", "fields": ["price", "side", "symbol"]}])

    def test_fee_coverage_is_separate_from_execution_coverage(self):
        self.capture["fees"] = self.capture["fees"][:1]
        self.capture["coverage"]["fees"]["state"] = "partial"
        self.assertEqual(self.report()["status"], "INCOMPLETE")
        self.assertEqual(self.codes(), {"COVERAGE_INCOMPLETE", "MISSING_FEE"})

    def test_currency_orphan_and_prior_execution_fee_not_guessed(self):
        self.capture["fees"][0]["currency"] = "CNY"
        self.capture["fees"][1]["exec_id"] = "b.0"
        self.assertTrue({"FEE_CURRENCY_MISMATCH", "MISSING_FEE", "FEE_MISMATCH",
                         "FEE_WITHOUT_OBSERVED_EXECUTION", "UNEXPECTED_FEE"} <= self.codes())

    def test_cash_basis_is_not_treated_as_broker_buying_power(self):
        self.capture["account_snapshot"]["cash_basis"] = "broker_buying_power"
        self.assertEqual(self.report()["status"], "INCOMPLETE")
        self.assertEqual(self.codes(), {"CASH_BASIS_UNSUPPORTED"})

    def test_positions_and_cash_are_independently_compared(self):
        self.capture["account_snapshot"].update(positions={"US:DEMO": 59}, settled_cash="1379.41")
        self.assertEqual(self.codes(), {"POSITIONS_MISMATCH", "CASH_MISMATCH"})

    def test_late_journal_event_invalidates_capture_window(self):
        self.journal["events"].append({"at": "2026-09-30T14:00:16Z", "type": "link", "connected": False})
        self.assertEqual(self.report()["status"], "INCOMPLETE")
        self.assertTrue(self.report()["local_oms_interlock"])

    def test_matching_observations_do_not_release_local_reconnect_interlock(self):
        self.journal["events"].pop()
        r = self.report()
        self.assertEqual(r["status"], "MATCHED_OFFLINE")
        self.assertTrue(r["local_oms_interlock"])

    def test_no_end_of_day_position_snapshot_means_incomplete(self):
        self.capture["account_snapshot"] = None
        self.assertEqual(self.report()["status"], "INCOMPLETE")
        self.assertEqual(self.codes(), {"MISSING_ACCOUNT_SNAPSHOT"})

    def test_valid_open_pending_cancel_order_matches_but_is_not_closed(self):
        self.journal["events"] = self.journal["events"][:5]
        self.journal["events"].append({"at": "2026-09-30T14:00:05Z", "type": "fee",
                                       "execution_id": "a.1", "currency": "USD", "amount": "0.40"})
        self.capture["open_orders"] = [dict(self.capture["completed_orders"].pop(),
                                            status="PendingCancel", filled_qty=40)]
        self.capture["executions"].pop(0)
        self.capture["fees"].pop()
        self.capture["account_snapshot"].update(positions={"US:DEMO": 40}, settled_cash="1599.60")
        self.assertEqual(self.report()["status"], "MATCHED_OFFLINE")

    def test_unknown_local_order_cannot_match_empty_history(self):
        self.journal["events"] = self.journal["events"][:2]
        self.journal["events"].append({"at": "2026-09-30T14:00:02Z", "type": "status",
                                       "order_id": "o1", "status": "UNKNOWN"})
        self.capture.update(completed_orders=[], executions=[], fees=[])
        self.capture["account_snapshot"].update(positions={}, settled_cash="2000.00")
        self.assertEqual(self.report()["status"], "MISMATCH")
        self.assertEqual(self.codes(), {"LOCAL_ORDER_OUTCOME_UNKNOWN", "MISSING_ORDER"})

    def test_lost_fee_on_both_sides_never_matches(self):
        self.journal["events"].pop()
        self.journal["events"].pop(9)
        self.capture["fees"].pop(0)
        self.capture["account_snapshot"]["settled_cash"] = "1379.80"
        self.assertEqual(self.codes(), {"MISSING_LOCAL_FEE", "MISSING_FEE"})

    def test_capture_time_must_be_same_venue_date(self):
        self.capture["as_of"] = "2026-10-01T04:00:00Z"
        with self.assertRaisesRegex(ValueError, "New York session date"):
            self.report()

    def test_cli_byte_repeatable_and_does_not_create_db(self):
        with tempfile.TemporaryDirectory() as d:
            scratch = Path(d)
            cmd = [sys.executable, "-S", str(ROOT / "stocklab.py"), "--db", str(scratch / "absent.sqlite3"),
                   "paper-observe", "ibkr", str(JOURNAL)]
            a = subprocess.run(cmd + [str(CAPTURE), "--require-match"], cwd=scratch,
                               capture_output=True, check=True)
            b = subprocess.run(cmd + [str(CAPTURE), "--require-match"], cwd=scratch,
                               capture_output=True, check=True)
            self.assertEqual(a.stdout, b.stdout)
            self.assertEqual(list(scratch.iterdir()), [])
            self.assertEqual(json.loads(a.stdout)["input_sha256"]["capture"],
                             hashlib.sha256(CAPTURE.read_bytes()).hexdigest())
            path = scratch / "incomplete.json"
            self.capture["coverage"]["fees"]["state"] = "partial"
            path.write_text(json.dumps(self.capture), encoding="utf-8")
            c = subprocess.run(cmd + [str(path), "--require-match"], cwd=scratch, capture_output=True)
            self.assertEqual(c.returncode, 2, c.stderr)
            path.write_text('{"schema":1,"schema":1}', encoding="utf-8")
            c = subprocess.run(cmd + [str(path), "--require-match"], cwd=scratch, capture_output=True)
            self.assertEqual(c.returncode, 1, c.stderr)
            self.assertIn(b"duplicate JSON key", c.stderr)


if __name__ == "__main__":
    unittest.main()
