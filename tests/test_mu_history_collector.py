import csv
import hashlib
import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from scripts import collect_mu_history as mu


class NormalizeTests(unittest.TestCase):
    def setUp(self):
        self.sessions = ["2026-12-14", "2026-12-15", "2026-12-16"]
        self.records = [
            {"date": day + "T00:00:00.000Z", "close": close, "adjClose": adj,
             "divCash": dividend, "splitFactor": split}
            for day, close, adj, dividend, split in [
                (self.sessions[0], 100, 99, 0, 1),
                (self.sessions[1], 101, 100, 0.115, 1),
                (self.sessions[2], 102, 101, 0, 1),
            ]
        ]

    def test_uses_raw_close_and_records_dividend(self):
        rows, actions = mu.normalize_records(self.records, self.sessions)
        self.assertEqual([r["close"] for r in rows], ["100", "101", "102"])
        self.assertEqual(actions, [{"date": "2026-12-15", "dividend": "0.115", "split_factor": "1"}])
        self.assertEqual(tuple(rows[0]), mu.CSV_FIELDS)

    def test_rejects_missing_session_duplicate_and_missing_action_fields(self):
        with self.assertRaisesRegex(ValueError, "coverage mismatch"):
            mu.normalize_records(self.records[:-1], self.sessions)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            mu.normalize_records(self.records + [self.records[-1]], self.sessions)
        broken = [dict(row) for row in self.records]
        del broken[0]["splitFactor"]
        with self.assertRaisesRegex(ValueError, "missing one"):
            mu.normalize_records(broken, self.sessions)

    def test_rejects_non_session_and_invalid_close(self):
        sessions = ["2026-12-11", "2026-12-14", "2026-12-15"]
        broken = [dict(row) for row in self.records]
        for row, day in zip(broken, sessions):
            row["date"] = day + "T00:00:00Z"
        broken[1]["date"] = "2026-12-13T00:00:00Z"
        with self.assertRaisesRegex(ValueError, "unexpected/non-session"):
            mu.normalize_records(broken, sessions)
        broken = [dict(row) for row in self.records]
        broken[0]["close"] = "0"
        with self.assertRaisesRegex(ValueError, "must be positive"):
            mu.normalize_records(broken, self.sessions)


class DatasetValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.csv_path = self.root / "mu.csv"
        self.manifest_path = self.root / "mu.csv.manifest.json"
        self.sessions = [f"2026-12-{day:02d}" for day in range(1, 13)]
        rows = [{"symbol": "US:MU", "date": day, "close": str(100 + i), "currency": "USD"}
                for i, day in enumerate(self.sessions)]
        csv_text = mu.render_csv(rows)
        self.csv_path.write_text(csv_text, encoding="utf-8")
        manifest = {
            "provider": "Tiingo EOD API", "symbol": "US:MU", "currency": "USD", "price_basis": "raw_as_traded",
            "price_field": "close", "adjusted_price_field_not_used": "adjClose",
            "actual_sessions": len(rows), "start_date": rows[0]["date"], "end_date": rows[-1]["date"],
            "csv_sha256": hashlib.sha256(csv_text.encode()).hexdigest(),
            "actions": [{"date": self.sessions[4], "dividend": "0.115", "split_factor": "1"}],
            "dividend_event_count": 1, "split_event_count": 0,
        }
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    @patch.object(mu, "expected_sessions_between")
    def test_pass_with_limitation_without_independent_action_reference(self, calendar):
        calendar.return_value = (self.sessions, "test calendar")
        args = Namespace(csv=self.csv_path, manifest=self.manifest_path, min_sessions=10,
                         actions_reference=None)
        status = mu.validate(args)
        self.assertEqual(status, "PASS_WITH_LIMITATION")

    @patch.object(mu, "expected_sessions_between")
    def test_independent_action_reference_can_pass(self, calendar):
        calendar.return_value = (self.sessions, "test calendar")
        ref = self.root / "actions.csv"
        ref.write_text("date,dividend,split_factor\n" + f"{self.sessions[4]},0.115,1\n", encoding="utf-8")
        args = Namespace(csv=self.csv_path, manifest=self.manifest_path, min_sessions=10,
                         actions_reference=ref)
        self.assertEqual(mu.validate(args), "PASS")

    @patch.object(mu, "expected_sessions_between")
    def test_rejects_session_gap_and_action_mismatch(self, calendar):
        calendar.return_value = (self.sessions + ["2026-12-13"], "test calendar")
        args = Namespace(csv=self.csv_path, manifest=self.manifest_path, min_sessions=10,
                         actions_reference=None)
        with self.assertRaisesRegex(ValueError, "Trading-session mismatch"):
            mu.validate(args)
        calendar.return_value = (self.sessions, "test calendar")
        ref = self.root / "wrong-actions.csv"
        ref.write_text("date,dividend,split_factor\n" + f"{self.sessions[4]},0.100,1\n", encoding="utf-8")
        args.actions_reference = ref
        with self.assertRaisesRegex(ValueError, "cross-check mismatch"):
            mu.validate(args)

    def test_rejects_modified_csv_hash(self):
        manifest = json.loads(self.manifest_path.read_text())
        manifest["csv_sha256"] = "0" * 64
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        args = Namespace(csv=self.csv_path, manifest=self.manifest_path, min_sessions=10,
                         actions_reference=None)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            mu.validate(args)

    @patch.object(mu, "expected_sessions_between")
    def test_rejects_split_until_calibration_simulator_supports_share_adjustment(self, calendar):
        calendar.return_value = (self.sessions, "test calendar")
        manifest = json.loads(self.manifest_path.read_text())
        manifest["actions"] = [{"date": self.sessions[4], "dividend": "0", "split_factor": "2"}]
        manifest["dividend_event_count"] = 0
        manifest["split_event_count"] = 1
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        args = Namespace(csv=self.csv_path, manifest=self.manifest_path, min_sessions=10,
                         actions_reference=None)
        with self.assertRaisesRegex(ValueError, "does not apply split-driven share-quantity changes"):
            mu.validate(args)


if __name__ == "__main__":
    unittest.main()
