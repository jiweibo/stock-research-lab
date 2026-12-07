from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import paper_emgm_check


ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "examples/emgm-sdk-export-synthetic.json"
UI = ROOT / "examples/emgm-ui-witness-synthetic.json"


class EmgmCheckTests(unittest.TestCase):
    def setUp(self):
        self.raw = json.loads(RAW.read_bytes(), parse_float=Decimal)
        self.ui = json.loads(UI.read_bytes())

    def result(self):
        return paper_emgm_check.check(self.raw, self.ui)

    def test_ready_shape_and_independent_witness_not_broker_verification(self):
        result = self.result()
        self.assertEqual(result["readiness"], "READY_FOR_OFFLINE_REVIEW")
        self.assertEqual(result["manual_witness"], "ORDER_AND_REQUESTED_FILLS_SEEN")
        self.assertEqual(result["linked_execution_count"], 1)
        self.assertFalse(result["broker_session_verified"])
        self.assertFalse(result["complete_reconciliation"])
        self.assertIn("confirmed_fees", result["unproven"])

    def test_missing_query_differs_from_empty(self):
        queries = self.raw["queries"]
        del queries["orders"]
        queries["positions"]["data"] = []
        result = self.result()
        self.assertEqual(result["queries"]["orders"]["state"], "NOT_CAPTURED")
        self.assertEqual(result["queries"]["positions"]["state"], "EMPTY_QUERY_NOT_PROOF_OF_ABSENCE")
        self.assertEqual(result["manual_witness"], "ORDERS_NOT_USABLE")
        self.assertEqual(result["readiness"], "INCOMPLETE")

    def test_unusable_channel_does_not_hide_what_else_was_captured(self):
        self.raw["queries"]["executions"]["data"][0]["account_id"] = "other-private-account"
        result = self.result()
        self.assertEqual(result["queries"]["executions"]["state"], "UNUSABLE")
        self.assertEqual(result["queries"]["cash"]["state"], "ROWS_CAPTURED")
        self.assertEqual(result["manual_witness"], "EXECUTIONS_NOT_USABLE")
        self.assertNotIn("other-private-account", json.dumps(result))

    def test_missing_id_does_not_match_same_symbol_and_quantity(self):
        self.raw["queries"]["orders"]["data"][0]["order_id"] = ""
        result = self.result()
        self.assertIn("ORDER_ROW_NOT_COMPARABLE", result["findings"])
        self.assertEqual(result["manual_witness"], "ORDER_NOT_SEEN_IN_CAPTURE")

    def test_same_id_but_incompatible_exec_order_is_not_witnessed(self):
        self.raw["queries"]["executions"]["data"][0]["order_id"] = "other-counter"
        result = self.result()
        self.assertIn("EXECUTION_WITHOUT_COMPARABLE_ORDER", result["findings"])
        self.assertEqual(result["manual_witness"], "EXECUTION_LINK_DIFFERS")

    def test_duplicate_decimal_encodings_idempotent_conflicts_fail_closed(self):
        fills = self.raw["queries"]["executions"]["data"]
        fills.append(dict(fills[0], price="10.000"))
        self.assertEqual(self.result()["linked_execution_count"], 1)
        fills.append(dict(fills[0], volume=99))
        self.assertEqual(self.result()["manual_witness"], "CONFLICTING_SAMPLE")

    def test_scope_and_time_gate_ui_comparison(self):
        self.ui["account_alias"] = "other"
        self.assertEqual(self.result()["manual_witness"], "SCOPE_DOES_NOT_MATCH")
        self.ui["account_alias"] = "SYNTH-CN"
        self.ui["observed_at"] = self.raw["capture_started_at"]
        self.assertEqual(self.result()["manual_witness"], "TIMING_UNPROVEN")
        self.ui["observed_at"] = "2026-09-30T01:30:06Z"
        del self.raw["capture_started_at"]
        self.assertEqual(self.result()["manual_witness"], "TIMING_UNPROVEN")
        self.assertEqual(self.result()["timing"], "START_NOT_RECORDED")

    def test_gap_or_out_of_order_receipts_make_witness_unproven(self):
        self.raw["link_gap"] = True
        self.assertEqual(self.result()["manual_witness"], "TIMING_UNPROVEN")
        self.raw["link_gap"] = False
        self.raw["queries"]["executions"]["received_at"] = "2026-09-30T01:30:07Z"
        self.assertEqual(self.result()["timing"], "INVALID_CAPTURE_WINDOW")
        self.assertEqual(self.result()["readiness"], "INCOMPLETE")

    def test_asynchronous_cumulative_fill_disagreement_is_not_ready(self):
        self.raw["queries"]["orders"]["data"][0]["filled_volume"] = 40
        result = self.result()
        self.assertIn("CUMULATIVE_FILL_DIFFERS_FROM_CAPTURED_FILLS", result["findings"])
        self.assertEqual(result["manual_witness"], "ORDER_DETAILS_DIFFER")

    def test_order_only_witness_does_not_claim_trade_coverage(self):
        self.raw["queries"]["orders"]["data"][0].update(status=5, filled_volume=0)
        self.raw["queries"]["executions"]["data"] = []
        self.ui.update(status="CANCELED", filled_volume=0, exec_ids=[])
        result = self.result()
        self.assertEqual(result["manual_witness"], "ORDER_SEEN_ONLY")
        self.assertEqual(result["linked_execution_count"], 0)
        self.assertEqual(result["readiness"], "INCOMPLETE")

    def test_unusable_status_under_same_order_id_does_not_certify_witness(self):
        rows = self.raw["queries"]["orders"]["data"]
        rows.append(dict(rows[0], status=10))
        self.assertEqual(self.result()["manual_witness"], "CONFLICTING_SAMPLE")

    def test_zero_fill_witness_cannot_pass_when_a_fill_is_visible(self):
        self.raw["queries"]["orders"]["data"][0].update(status=5, filled_volume=0)
        self.ui.update(status="CANCELED", filled_volume=0, exec_ids=[])
        self.assertEqual(self.result()["manual_witness"], "CAPTURED_FILLS_CONTRADICT_ORDER")

    def test_cli_outputs_only_redacted_diagnostics_and_exit_codes(self):
        cli = [sys.executable, "-S", str(ROOT / "stocklab.py"), "paper-observe", "emgm-check"]
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "private-filename.json"
            src.write_bytes(RAW.read_bytes())
            run = subprocess.run(cli + [str(src), "--witness", str(UI), "--require-ready", "--require-witness"],
                                 cwd=d, capture_output=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            for value in (str(src), "synthetic-sdk-id", "SYNTH-CN", "counter-001", "cb.1", "SHSE.600001", "8995"):
                self.assertNotIn(value.encode(), run.stdout)
            missing = subprocess.run(cli + [str(src), "--require-witness"], cwd=d, capture_output=True)
            self.assertEqual(missing.returncode, 2)
            src.write_text('{"sensitive-input-key":"sensitive-input-value"}')
            invalid = subprocess.run(cli + [str(src)], cwd=d, capture_output=True)
            self.assertEqual(invalid.returncode, 1)
            self.assertNotIn(b"sensitive", invalid.stdout + invalid.stderr)
            self.assertEqual(list(Path(d).iterdir()), [src])
