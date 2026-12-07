import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal, localcontext

import oms


ROOT = Path(__file__).resolve().parents[1]
USD = ROOT / "examples/oms-us-synthetic.json"
CNY = ROOT / "examples/oms-cn-synthetic.json"


def sample(path=USD):
    return json.loads(path.read_text(encoding="utf-8"))


def event(second, kind, **fields):
    return {"at": f"2026-09-30T14:00:{second:02}Z", "type": kind, **fields}


def intent(second, oid="o2", **fields):
    defaults = {"symbol": "US:DEMO", "side": "BUY", "qty": 1, "limit": "10", "fee_reserve": "1"}
    defaults.update(fields)
    return event(second, "intent", order_id=oid, **defaults)


class OMS(unittest.TestCase):
    def short(self, n):
        case = sample()
        case["events"] = case["events"][:n]
        return case

    def test_partial_cancel_and_fee_followup(self):
        r = oms.replay(self.short(5))
        self.assertEqual(r["orders"]["o1"]["status"], "PENDING_CANCEL")
        self.assertEqual(r["orders"]["o1"]["reserved_qty"], 60)
        self.assertEqual(Decimal(r["reserved_cash"]), 662)
        r = oms.replay(self.short(8))
        o = r["orders"]["o1"]
        self.assertEqual((o["status"], o["filled_qty"], o["reserved_qty"]), ("CANCELED", 60, 0))
        self.assertTrue(o["terminal_confirmed"])
        self.assertEqual(o["gross"], "620.00")
        self.assertIsNone(o["net"])
        self.assertEqual(o["missing_fee_count"], 1)
        self.assertEqual(r["reserved_cash"], "1.80")
        r = oms.replay(sample())
        self.assertEqual(r["orders"]["o1"]["net"], "620.60")
        self.assertEqual(r["positions"], {"US:DEMO": 60})
        self.assertEqual(r["reserved_cash"], "0.00")
        self.assertFalse(r["risk_interlock"])
        self.assertEqual(r["reconciliation"]["status"], "MATCHED")

    def test_cancel_before_final_execution_keeps_reserve(self):
        case = self.short(10)
        e = case["events"]
        e[6], e[7] = dict(e[7], at=e[6]["at"]), dict(e[6], at=e[7]["at"])
        truncated = dict(case, events=e[:7])
        r = oms.replay(truncated)
        self.assertFalse(r["orders"]["o1"]["terminal_confirmed"])
        self.assertEqual(r["orders"]["o1"]["reserved_qty"], 60)
        self.assertIn("TERMINAL_QUANTITY_MISMATCH:o1", r["issues"])
        r = oms.replay(case)
        self.assertEqual(r["orders"]["o1"]["net"], "620.60")
        self.assertEqual(r["issues"], [])

    def test_status_never_creates_execution(self):
        case = self.short(3)
        case["events"].append(event(3, "status", order_id="o1", status="FILLED", filled_qty=100))
        r = oms.replay(case)
        self.assertEqual(r["positions"], {})
        self.assertFalse(r["orders"]["o1"]["terminal_confirmed"])
        self.assertEqual(r["orders"]["o1"]["reserved_qty"], 100)

    def test_duplicate_and_regressive_status_do_not_reopen(self):
        case = self.short(10)
        for sec, i in ((13, 6), (14, 7), (15, 5), (16, 8), (17, 1)):
            case["events"].append(dict(case["events"][i], at=event(sec, "x")["at"]))
        r = oms.replay(case)
        self.assertEqual(r["orders"]["o1"]["net"], "620.60")
        self.assertEqual(r["orders"]["o1"]["reserved_qty"], 0)
        self.assertEqual([a["result"] for a in r["audit"][-5:]],
                         ["DUPLICATE_EXECUTION", "DUPLICATE_STATUS", "DUPLICATE_FEE",
                          "IGNORED_AFTER_TERMINAL", "DUPLICATE_INTENT"])

    def test_fee_before_execution_is_not_applied_to_another_fill(self):
        r = oms.replay(self.short(6))
        self.assertIn("ORPHAN_FEE:b.1", r["issues"])
        self.assertEqual(r["orders"]["o1"]["known_fees"], "0")
        self.assertEqual(r["orders"]["o1"]["missing_fee_count"], 1)

    def test_correction_replaces_not_accumulates_and_needs_own_fee(self):
        case = self.short(10)
        case["events"].append(event(13, "execution", order_id="o1", execution_id="a.2",
                                   family="a", revision=2, qty=40, price="10.50"))
        r = oms.replay(case)
        self.assertEqual(r["positions"], {"US:DEMO": 60})
        self.assertEqual(r["orders"]["o1"]["gross"], "640.00")
        self.assertEqual(r["orders"]["o1"]["known_fees"], "0.20")
        self.assertIsNone(r["orders"]["o1"]["net"])
        self.assertFalse(r["executions"]["a.1"]["active"])
        case["events"].append(event(14, "fee", execution_id="a.2", currency="USD", amount="0.50"))
        self.assertEqual(oms.replay(case)["orders"]["o1"]["net"], "640.70")

    def test_old_execution_after_correction_does_not_restore_it(self):
        case = self.short(3)
        for second, rev, price in ((3, 2, "10.50"), (4, 1, "10.00")):
            case["events"].append(event(second, "execution", order_id="o1", execution_id=f"a.{rev}",
                                       family="a", revision=rev, qty=40, price=price))
        r = oms.replay(case)
        self.assertEqual(r["active_execution_ids"], ["a.2"])
        self.assertEqual(r["orders"]["o1"]["gross"], "420.00")
        self.assertEqual(r["audit"][-1]["result"], "SUPERSEDED_EXECUTION")

    def test_conflicting_execution_id_quarantined(self):
        case = self.short(10)
        case["events"].append(dict(case["events"][3], at=event(13, "x")["at"], qty=30))
        r = oms.replay(case)
        self.assertIn("CONFLICTING_EXECUTION_ID:a.1", r["issues"])
        self.assertEqual(r["orders"]["o1"]["filled_qty"], 60)
        self.assertTrue(r["risk_interlock"])

    def test_fee_currency_and_fee_conflict_are_separate_from_fill_state(self):
        case = self.short(10)
        case["events"][-1]["currency"] = "CNY"
        case["events"].append(event(13, "fee", execution_id="a.1", currency="USD", amount="0.40"))
        r = oms.replay(case)
        self.assertIn("FEE_CURRENCY_MISMATCH:a.1", r["issues"])
        self.assertIn("CONFLICTING_FEE:a.1", r["issues"])
        self.assertEqual(r["orders"]["o1"]["status"], "CANCELED")
        self.assertIsNone(r["orders"]["o1"]["net"])

    def test_reconnect_alone_does_not_unlock_risk(self):
        case = self.short(12)
        case["events"].append(intent(12))
        r = oms.replay(case)
        self.assertTrue(r["risk_interlock"])
        self.assertEqual(r["audit"][-1]["reasons"], ["RECONCILIATION_REQUIRED"])

    def test_complete_blank_evidence_does_not_resolve_uncertain_order(self):
        case = self.short(2)
        case["events"].append(event(2, "status", order_id="o1", status="UNKNOWN"))
        e = dict(sample()["events"][-1], orders={}, executions={}, fees={}, positions={},
                 settled_cash="2000.00", through=event(2, "x")["at"])
        case["events"].extend([e, intent(13, oid="o1", qty=100, limit="11", fee_reserve="2"), intent(14)])
        r = oms.replay(case)
        self.assertEqual(r["unknown_orders"], ["o1"])
        self.assertEqual(r["orders"]["o1"]["reserved_qty"], 100)
        self.assertIn("ORDER_OUTCOME_UNKNOWN:o1", r["reconciliation"]["findings"])
        self.assertEqual(r["audit"][-2]["result"], "DUPLICATE_INTENT")
        self.assertEqual(r["audit"][-1]["result"], "BLOCKED")

    def test_independent_position_mismatch_and_incomplete_history_block(self):
        case = sample()
        e = case["events"][-1]
        e["positions"]["US:DEMO"] = 59
        e["coverage"]["completed_orders"] = False
        case["events"].append(intent(13))
        r = oms.replay(case)
        self.assertIn("POSITIONS_MISMATCH", r["reconciliation"]["findings"])
        self.assertIn("INCOMPLETE_COVERAGE", r["reconciliation"]["findings"])
        self.assertEqual(r["audit"][-1]["reasons"], ["RECONCILIATION_REQUIRED"])

    def test_cash_and_execution_content_are_checked_not_only_ids(self):
        case = sample()
        e = case["events"][-1]
        e["executions"]["a.1"]["price"] = "11"
        e["settled_cash"] = "1379.41"
        e["fees"]["a.1"] = "0.41"
        self.assertEqual(oms.replay(case)["reconciliation"]["findings"],
                         ["CASH_MISMATCH", "EXECUTION_MISMATCH:a.1", "FEE_UNRECONCILED:a.1"])

    def test_new_execution_evidence_marks_previous_snapshot_stale(self):
        case = sample()
        case["events"].append(event(13, "execution", order_id="o1", execution_id="a.2",
                                   family="a", revision=2, qty=40, price="10.50"))
        self.assertEqual(oms.replay(case)["reconciliation"]["status"], "STALE")

    def test_notional_and_quote_limits(self):
        case = sample()
        case["events"].extend([intent(13, qty=121), intent(14, oid="o3", qty=90),
                               intent(15, oid="o4", qty=130), intent(31, oid="o5")])
        r = oms.replay(case)
        self.assertIn("ORDER_LIMIT", r["audit"][-4]["reasons"])
        self.assertIn("DAILY_LIMIT", r["audit"][-3]["reasons"])
        self.assertIn("SYMBOL_LIMIT", r["audit"][-2]["reasons"])
        self.assertIn("MISSING_OR_STALE_QUOTE", r["audit"][-1]["reasons"])
        self.assertEqual(r["daily_committed_notional"], "1100.00")

    def test_insufficient_cash_blocks_buy_even_with_valid_quote(self):
        case = self.short(2)
        case["opening"]["settled_cash"] = "1101.99"
        self.assertEqual(oms.replay(case)["audit"][-1]["reasons"], ["CASH_LIMIT"])

    def test_cn_buys_are_not_same_session_sellable(self):
        r = oms.replay(sample(CNY))
        self.assertEqual(r["positions"], {"CN:600001": 200})
        self.assertEqual(r["sellable_available"], {"CN:600001": 100})
        self.assertEqual(r["audit"][-1]["reasons"], ["SELLABLE_LIMIT"])

    def test_sell_does_not_credit_buying_power(self):
        case = self.short(1)
        case["opening"].update(positions={"US:DEMO": 10}, sellable={"US:DEMO": 10})
        case["events"] += [intent(1, side="SELL", qty=10),
                           event(2, "status", order_id="o2", status="SUBMITTED"),
                           event(3, "execution", order_id="o2", execution_id="a.1", family="a",
                                 revision=1, qty=10, price="11"),
                           event(4, "fee", execution_id="a.1", currency="USD", amount="1"),
                           event(5, "status", order_id="o2", status="FILLED", filled_qty=10)]
        r = oms.replay(case)
        self.assertEqual(r["positions"], {})
        self.assertEqual(r["orders"]["o2"]["net"], "109")
        self.assertEqual(r["available_cash"], "1999.00")

    def test_market_and_sellable_baseline_are_validated(self):
        case = sample(CNY)
        case["opening"]["positions"]["US:DEMO"] = 0
        with self.assertRaisesRegex(ValueError, "journal market"):
            oms.replay(case)
        case = sample(CNY)
        case["opening"]["sellable"]["CN:600001"] = 101
        with self.assertRaisesRegex(ValueError, "opening sellable"):
            oms.replay(case)

    def test_oversized_fill_and_fee_block_but_remain_visible(self):
        case = self.short(3)
        case["events"] += [event(3, "execution", order_id="o1", execution_id="x.1",
                                 family="x", revision=1, qty=101, price="12"),
                           event(4, "fee", execution_id="x.1", currency="USD", amount="3")]
        r = oms.replay(case)
        self.assertEqual(r["positions"], {"US:DEMO": 101})
        self.assertEqual(r["issues"], ["FEE_CAP_EXCEEDED:o1", "FILL_OUTSIDE_LIMIT:x.1", "OVERFILL:o1"])
        self.assertTrue(r["risk_interlock"])

    def test_working_sell_reserves_position_and_cancel_releases_it(self):
        case = self.short(1)
        case["opening"].update(positions={"US:DEMO": 10}, sellable={"US:DEMO": 10})
        case["events"] += [intent(1, side="SELL", qty=8),
                           event(2, "status", order_id="o2", status="SUBMITTED"),
                           intent(3, oid="other", side="SELL", qty=3),
                           event(4, "status", order_id="o2", status="CANCELED", filled_qty=0),
                           intent(5, oid="after", side="SELL", qty=3)]
        r = oms.replay(case)
        self.assertEqual(r["audit"][3]["reasons"], ["SELLABLE_LIMIT"])
        self.assertEqual(r["audit"][-1]["result"], "INTENT_RESERVED")
        self.assertEqual(r["sellable_available"], {"US:DEMO": 7})

    def test_decimal_context_does_not_change_results(self):
        with localcontext() as context:
            context.prec = 3
            r = oms.replay(sample())
        self.assertEqual(r["orders"]["o1"]["net"], "620.60")
        self.assertEqual(r["reconciliation"]["status"], "MATCHED")

    def test_bad_event_and_duplicate_keys_are_rejected(self):
        case = sample()
        case["events"][1]["qty"] = True
        with self.assertRaisesRegex(ValueError, "event 2.*quantity"):
            oms.replay(case)
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            json.loads('{"x":1,"x":2}', object_pairs_hook=oms.json_object)

    def test_cli_is_read_only_deterministic_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            script = ROOT / "stocklab.py"
            opts = [sys.executable, "-S", str(script), "--db", str(home / "absent.sqlite3"),
                    "oms", "replay"]
            cmd = opts + [str(USD), "--require-matched"]
            a = subprocess.run(cmd, check=True, capture_output=True, cwd=home)
            b = subprocess.run(cmd, check=True, capture_output=True, cwd=home)
            self.assertEqual(a.stdout, b.stdout)
            self.assertEqual(json.loads(a.stdout)["mode"], "offline")
            self.assertEqual(list(home.iterdir()), [])
            r = subprocess.run(opts + [str(CNY), "--require-matched"], capture_output=True, cwd=home)
            self.assertEqual(r.returncode, 2, r.stderr)
            # Changing offset or input ordering by hand isn't accepted as chronology.
            bad = home / "bad.json"
            case = copy.deepcopy(sample())
            case["events"][3]["at"] = case["events"][0]["at"]
            bad.write_text(json.dumps(case))
            r = subprocess.run(opts + [str(bad)], capture_output=True, cwd=home)
            self.assertEqual(r.returncode, 1)
            self.assertIn(b"timestamps", r.stderr)


if __name__ == "__main__":
    unittest.main()
