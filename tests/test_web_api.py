"""Contract tests for the optional local Web Console API."""
import unittest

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
