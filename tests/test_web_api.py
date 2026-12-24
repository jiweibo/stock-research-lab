"""Contract tests for the optional local Web Console API."""
import os
import unittest
from unittest.mock import patch

try:
    from fastapi.testclient import TestClient
    from webapp.api import app
except ImportError:  # Optional web dependencies are installed by the web CI job.
    TestClient = None
    app = None


@unittest.skipIf(TestClient is None, "install requirements-web.txt to run Web Console tests")
class WebApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_health_is_local_only(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertFalse(response.json()["broker_order_api"])

    def test_stock_demo_is_isolated_and_never_trades(self):
        with patch("market_data.av_get", side_effect=AssertionError):
            response = self.client.post("/api/analysis", json={
                "mode": "demo", "symbol": "US:DEMO", "current_weight_pct": "0", "max_weight_pct": 10,
            })
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            self.assertTrue(result["synthetic"])
            self.assertFalse(result["executable"])
            self.assertEqual(result["decision"]["selected"], "WAIT")
            self.assertEqual(len(result["prices"]), 100)
            self.assertEqual(set(result["signals"]), {"sma", "dual_sma", "momentum"})
            for extra in ({"symbol":"MU"}, {"current_weight_pct": True}, {"broker":"TIGER"},
                          {"tiger_paper": "/path"}, {"submit": True}, {"max_weight_pct": -1}):
                invalid = {"mode":"demo", "symbol":"US:DEMO"} | extra
                self.assertEqual(self.client.post("/api/analysis", json=invalid).status_code, 422)

    def test_cli_web_policy_parity_and_validation(self):
        import contextlib
        import io
        import json
        import stocklab

        for mode in ('legacy_half', 'transition_once', 'fixed_target'):
            payload = dict(mode='demo', symbol='US:DEMO', scope='price_only', reduce_mode=mode,
                           rsi_period=7, current_weight_pct=8, max_weight_pct=10)
            response = self.client.post('/api/analysis', json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(stocklab.main(['analyze', '--demo', '--json', '--scope', 'price_only',
                                                '--reduce-mode', mode, '--rsi-period', '7',
                                                '--weight', '8', '--cap', '10']), 0)
            self.assertEqual(response.json(), json.loads(output.getvalue()))
        for invalid in [dict(rsi_period=True), dict(rsi_period=250), dict(reduce_mode='other'),
                        dict(reduce_exposure='-1'), dict(rsi_max='NaN'), dict(scope='live')]:
            self.assertEqual(self.client.post('/api/analysis', json=payload | invalid).status_code, 422)

    def test_online_analysis_requires_server_and_browser_opt_in(self):
        payload = {"mode": "online", "symbol": "MU"}
        headers = {"host": "127.0.0.1:8000", "x-stocklab-quotes": "once",
                   "origin": "http://127.0.0.1:8000"}
        with patch.dict(os.environ, {"STOCKLAB_WEB_QUOTES": "0"}), patch("stock_analysis.analyze") as engine:
            engine.return_value = {"executable": False}
            self.assertFalse(self.client.get("/api/overview").json()["market_data_network_access"])
            self.assertEqual(self.client.post("/api/analysis", json=payload, headers=headers).status_code, 403)
            os.environ["STOCKLAB_WEB_QUOTES"] = "1"
            for changes in [{"x-stocklab-quotes":""},{"origin":"https://example.org"},{"host":"example.org"}]:
                self.assertEqual(self.client.post("/api/analysis", json=payload, headers=headers | changes).status_code, 403)
            engine.assert_not_called()
            res = self.client.post("/api/analysis", json=payload, headers=headers)
            self.assertEqual(res.status_code, 200, res.text)
            engine.assert_called_once()

    def test_strategy_catalog_matches_builtin_registry(self):
        response = self.client.get("/api/strategies")
        self.assertEqual(response.status_code, 200)
        items = response.json()["items"]
        self.assertEqual({item["name"] for item in items}, {"fixed_weight", "sma", "dual_sma", "momentum"})
        self.assertTrue(all(item["history_length"] >= 1 for item in items))

    def test_synthetic_evaluation_and_report(self):
        response = self.client.get("/api/demo/evaluation")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertIn("evaluation_sha256", result)
        self.assertIn("CN", result["books"])
        report = self.client.post("/api/evaluations/report", json={"evaluation": result})
        self.assertEqual(report.status_code, 200, report.text)
        self.assertIn("最终样本外累计净收益", report.text)

    def test_custom_evaluation_uses_validated_snapshot_and_config(self):
        inputs = self.client.get("/api/demo/inputs")
        self.assertEqual(inputs.status_code, 200, inputs.text)
        payload = inputs.json()
        response = self.client.post("/api/evaluations", json={
            "snapshot": payload["snapshot"], "config": payload["config"]
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["evaluation_sha256"], self.client.get("/api/demo/evaluation").json()["evaluation_sha256"])

    def test_report_rejects_tampered_evaluation(self):
        result = self.client.get("/api/demo/evaluation").json()
        result["evaluation_sha256"] = "0" * 64
        response = self.client.post("/api/evaluations/report", json={"evaluation": result})
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
