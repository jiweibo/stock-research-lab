import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
from types import SimpleNamespace as NS
import unittest

import paper_collect
import paper_tws


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/ibkr-paper-callback-staggered.json"
JOURNAL = ROOT / "examples/oms-us-synthetic.json"
STAMP = "2026-09-30T14:00:"


def load():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


class CallbackReplayTests(unittest.TestCase):
    def test_old_cash_keeps_original_receipt_and_fees_have_no_end_marker(self):
        result = paper_collect.normalize(load())
        o = result["observation"]
        self.assertIn("ACCOUNT_OBSERVATION_MISSING_OR_OLDER_THAN_EXECUTION", o["findings"])
        self.assertIn("FEES_MISSING_FOR_OBSERVED_EXECUTION", o["findings"])
        self.assertEqual(o["channel_end_markers"]["summary"]["at"], STAMP + "02Z")
        self.assertEqual(o["channel_end_markers"]["positions"]["at"], STAMP + "03Z")
        self.assertEqual(o["channel_end_markers"]["executions"]["at"], STAMP + "09Z")
        self.assertNotIn("fees", o["channel_end_markers"])
        cash = next(a for a in o["audit"] if a.get("channel") == "summary" and a["kind"] == "row")
        self.assertEqual(cash["at"], STAMP + "01Z")
        self.assertEqual(cash["payload"]["value"], "1600")
        c = result["capture"]
        self.assertIsNone(c["account_snapshot"])
        self.assertEqual(c["coverage"]["account"], {"state": "partial", "since": STAMP + "00Z",
                                                     "through": STAMP + "03Z"})
        self.assertEqual(c["fees"][0]["exec_id"], "a.1")

    def test_revision_fee_check_uses_active_full_id_but_keeps_receipts(self):
        tape = load()
        events = tape["events"]
        old_fee = next(e for e in events if e["channel"] == "fees" and e["kind"] == "row")
        old_exec = next(e for e in events if e["channel"] == "executions" and e["kind"] == "row")
        new_exec = dict(old_exec, at=STAMP + "07Z", payload=dict(old_exec["payload"], exec_id="a.02"))
        events.insert(events.index(old_exec), new_exec)  # Corrected callback arrives first.
        events.append(dict(old_fee, at=STAMP + "10Z", payload=dict(old_fee["payload"], exec_id="b.1")))
        result = paper_collect.normalize(tape)
        self.assertIn("FEES_MISSING_FOR_OBSERVED_EXECUTION", result["observation"]["findings"])
        events.remove(old_fee)
        events.append(dict(old_fee, at=STAMP + "10Z", payload=dict(old_fee["payload"], exec_id="a.02")))
        result = paper_collect.normalize(tape)
        self.assertNotIn("FEES_MISSING_FOR_OBSERVED_EXECUTION", result["observation"]["findings"])
        self.assertEqual(result["observation"]["execution_revisions"],
                         {"superseded_by": {"a.1": "a.02"}, "unresolved_ids": []})
        self.assertEqual([r["exec_id"] for r in result["capture"]["executions"]],
                         ["a.02", "a.1", "b.1"])
        self.assertTrue(any(a.get("payload") == old_exec["payload"] and a["at"] == old_exec["at"]
                            for a in result["observation"]["audit"]))
        self.assertEqual(result["capture"]["coverage"]["executions"]["state"], "partial")

    def test_callback_revision_collision_remains_visible_to_observer(self):
        import paper_observe

        tape = load()
        first = next(e for e in tape["events"] if e["channel"] == "executions" and e["kind"] == "row")
        tape["events"].append(dict(first, at=STAMP + "10Z", payload=dict(first["payload"], exec_id="a.01")))
        result = paper_collect.normalize(tape)
        self.assertIn("EXECUTION_REVISION_NUMBER_COLLISION", result["observation"]["findings"])
        report = paper_observe.compare(json.loads(JOURNAL.read_text()), paper_collect.unpack(result))
        self.assertEqual(report["execution_revisions"], result["observation"]["execution_revisions"])
        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertIn("EXECUTION_REVISION_NUMBER_COLLISION", {f["code"] for f in report["findings"]})

    def test_1102_does_not_restore_orders_or_fee_continuity(self):
        tape = load()
        seq = next(i for i,e in enumerate(tape["events"]) if e["at"] == STAMP + "08Z")
        tape["events"][seq:seq] = [
            {"at": STAMP + "07Z", "kind": "link", "code": "DISCONNECTED"},
            {"at": STAMP + "08Z", "kind": "link", "code": "RESTORED_MARKET_DATA"}]
        result = paper_collect.normalize(tape)
        self.assertTrue(result["observation"]["gap_seen"])
        self.assertNotIn("executions", result["observation"]["channel_end_markers"])
        self.assertEqual([r["exec_id"] for r in result["capture"]["executions"]], ["a.1"])
        self.assertIn("POST_GAP_CALLBACK_IGNORED", result["observation"]["findings"])
        self.assertTrue(all(v["state"] != "complete" for v in result["capture"]["coverage"].values()))

    def test_unexpected_request_id_cannot_mark_complete(self):
        tape = load()
        tape["events"][-1]["request_id"] = "10000"
        result = paper_collect.normalize(tape)
        self.assertNotIn("executions", result["observation"]["channel_end_markers"])
        self.assertIn("UNSCOPED_CALLBACK_IGNORED", result["observation"]["findings"])

    def test_unmatched_fee_and_status_ids_are_scrubbed(self):
        tape = load()
        tape["events"].append({"at": STAMP + "10Z", "kind": "row", "channel": "fees",
                               "request_id": "async-fees",
                               "payload": {"exec_id": "PRIVATE-UNLINKED", "amount": "1", "currency": "USD"}})
        tape["events"].append({"at": STAMP + "10Z", "kind": "row", "channel": "order_status",
                               "request_id": "async-status",
                               "payload": {"perm_id": "987656789", "status": "Submitted", "filled_qty": 0}})
        result = paper_collect.normalize(tape)
        self.assertNotIn("PRIVATE-UNLINKED", json.dumps(result))
        self.assertNotIn("987656789", json.dumps(result))
        self.assertIn("FEE_WITHOUT_SCOPED_EXECUTION", result["observation"]["findings"])

    def test_missing_cumulative_filled_is_not_assumed_zero(self):
        tape = load()
        row = next(r for r in tape["events"] if r.get("channel") == "completed_orders" and r["kind"] == "row")
        row["payload"]["filled_qty"] = None
        r = paper_collect.normalize(tape)
        self.assertEqual(r["capture"]["completed_orders"], [])
        self.assertIn("ORDER_CUMULATIVE_FILL_UNPROVEN", r["observation"]["findings"])
        tape["events"].append({"at": STAMP + "10Z", "kind": "row", "channel": "order_status",
                               "request_id": "async-status",
                               "payload": {"perm_id": "812345678", "status": "Cancelled", "filled_qty": 60}})
        self.assertEqual(paper_collect.normalize(tape)["capture"]["completed_orders"][0]["filled_qty"], 60)
        tape["events"].append(dict(tape["events"][-1], payload=dict(tape["events"][-1]["payload"], filled_qty=40)))
        self.assertEqual(paper_collect.normalize(tape)["capture"]["completed_orders"], [])

    def test_bundle_never_promotes_claim_to_complete(self):
        r = paper_collect.normalize(load())
        r["capture"]["coverage"]["fees"]["state"] = "complete"
        with self.assertRaisesRegex(ValueError, "complete coverage"):
            paper_collect.unpack(r)

    def test_cli_requires_read_only_confirmation_before_sdk_or_network(self):
        r = subprocess.run([sys.executable, "-S", str(ROOT / "stocklab.py"), "paper-collect", "ibkr",
                            "--port", "7497", "--client-id", "2", "--account-alias", "demo"],
                           capture_output=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"confirm-paper-read-only", r.stderr)

    def test_unsupported_money_scale_fails_without_truncation(self):
        self.assertEqual(paper_tws.decimal_text("10.40000000000"), "10.4")
        for value in ("1E-999999999", "0.00000001", "NaN"):
            with self.assertRaises(ValueError):
                paper_tws.decimal_text(value)

    def test_cli_staggered_bundle_is_incomplete_not_a_write(self):
        cmd = [sys.executable, "-S", str(ROOT / "stocklab.py")]
        with tempfile.TemporaryDirectory() as t:
            store = Path(t)
            a = subprocess.run(cmd + ["--db", str(store / "absent.db"), "paper-collect", "replay",
                                      str(EXAMPLE)], check=True, capture_output=True, cwd=store)
            b = subprocess.run(cmd + ["paper-collect", "replay", str(EXAMPLE)], check=True,
                               capture_output=True, cwd=store)
            self.assertEqual(a.stdout, b.stdout)
            p = store / "capture.json"
            p.write_bytes(a.stdout)
            comparison = subprocess.run(cmd + ["paper-observe", "ibkr", str(JOURNAL), str(p),
                                                "--require-match"], capture_output=True, cwd=store)
            self.assertEqual(comparison.returncode, 2, comparison.stderr)
            self.assertEqual(json.loads(comparison.stdout)["status"], "INCOMPLETE")
            self.assertEqual(list(store.iterdir()), [p])


class MockWrapper:
    pass


class MockClient:
    calls = []
    expected_account = "DU123456"
    advertised = expected_account
    loss = False

    def __init__(self, wrapper):
        self.mock_stop = Event()
        self.online = False

    def connect(self, host, port, client):
        self.calls.append(("connect", host, port, client))
        self.online = True
        self.managedAccounts(self.advertised)
        self.nextValidId(12345)

    def run(self):
        self.mock_stop.wait(3)

    def isConnected(self):
        return self.online

    def disconnect(self):
        self.calls.append(("disconnect",))
        self.online = False
        self.mock_stop.set()
        self.connectionClosed()

    def reqAllOpenOrders(self):
        self.calls.append(("reqAllOpenOrders",))
        self.openOrderEnd()

    def reqCompletedOrders(self, api_only):
        self.calls.append(("reqCompletedOrders", api_only))
        self.completedOrdersEnd()

    def reqExecutions(self, req, filter_):
        self.calls.append(("reqExecutions", req, filter_.acctCode))
        xyz = NS(secType="STK", currency="USD", symbol="DEMO", exchange="NYSE")
        self.commissionAndFeesReport(NS(execId="test.1", currency="USD", commissionAndFees=0.4))
        self.execDetails(9999, xyz, NS(execId="not-scoped"))
        self.execDetails(req, xyz, NS(acctNumber=self.expected_account, execId="test.1", side="BOT", shares=1,
                                     price=10, permId=91))
        self.execDetailsEnd(req)

    def reqAccountSummary(self, req, group, tags):
        self.calls.append(("reqAccountSummary", req, group, tags))
        self.accountSummary(req, self.expected_account, "SettledCash", "1000", "USD")
        self.accountSummaryEnd(req)
        if self.loss:
            self.error(-1, 1234567, 1100, "sensitive error body", "")
            self.error(-1, 1102, "sensitive error body", "")

    def reqPositions(self):
        self.calls.append(("reqPositions",))
        self.positionEnd()

    def cancelAccountSummary(self, req):
        self.calls.append(("cancelAccountSummary", req))

    def cancelPositions(self):
        self.calls.append(("cancelPositions",))


class TransportTests(unittest.TestCase):
    def setUp(self):
        MockClient.calls = []
        MockClient.loss = False
        MockClient.advertised = MockClient.expected_account

    def collect(self, **kw):
        d = dict(port=7497, client_id=3, alias="DEMO", links={}, timeout=2, confirmed=True,
                 sdk=(MockWrapper, MockClient, NS), account=MockClient.expected_account,
                 clock=lambda: STAMP + "00Z")
        d.update(kw)
        return paper_tws.collect_local(**d)

    def test_transport_whitelist_and_read_only_cleanup(self):
        tape = self.collect()
        self.assertEqual(MockClient.calls, [
            ("connect", "127.0.0.1", 7497, 3),
            ("reqAllOpenOrders",), ("reqCompletedOrders", False),
            ("reqExecutions", 9101, "DU123456"), ("reqAccountSummary", 9102, "All", "TotalCashValue,SettledCash"),
            ("reqPositions",), ("cancelAccountSummary", 9102), ("cancelPositions",), ("disconnect",)])
        self.assertNotIn(MockClient.expected_account, json.dumps(tape))
        r = paper_collect.normalize(tape)
        self.assertEqual(r["capture"]["executions"][0]["qty"], 1)
        self.assertEqual(r["capture"]["fees"][0]["amount"], "0.4")
        self.assertIn("EXECUTION_OUTSIDE_SNAPSHOT_REQUEST", r["observation"]["findings"])

    def test_rejects_account_mismatch_and_multiple_before_requests(self):
        for value in ("U123456", "DU123456,DU654321"):
            MockClient.calls = []
            MockClient.advertised = value
            with self.assertRaisesRegex(ValueError, "no matching single Paper"):
                self.collect()
            self.assertEqual([c[0] for c in MockClient.calls], ["connect", "disconnect"])

    def test_rejects_unsafe_options_before_connecting(self):
        for args in (dict(port=7496), dict(client_id=0), dict(confirmed=False), dict(account="U123456"),
                     dict(alias=MockClient.expected_account)):
            with self.assertRaises(ValueError):
                self.collect(**args)
        self.assertEqual(MockClient.calls, [])

    def test_loss_between_markers_aborts_without_requery(self):
        MockClient.loss = True
        tape = self.collect()
        r = paper_collect.normalize(tape)
        calls = [c[0] for c in MockClient.calls]
        self.assertNotIn("reqPositions", calls)
        self.assertEqual(calls.count("reqExecutions"), 1)
        self.assertIn("RESTORED_MARKET_DATA", r["observation"]["findings"])
        self.assertTrue(r["observation"]["gap_seen"])
        self.assertNotIn("sensitive error body", json.dumps(r))


if __name__ == "__main__":
    unittest.main()
