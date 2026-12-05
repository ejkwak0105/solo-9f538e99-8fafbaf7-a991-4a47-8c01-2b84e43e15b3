"""Flask HTTP 层测试：路由、状态码、页面渲染与完整 API 剧本。

运行：cd /workspace && python3 -m unittest discover -s tests -v
"""

import json
import unittest

from app.server import app


class ServerApiTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.client.post("/api/reset", json={})

    def post_json(self, path, payload):
        return self.client.post(path, data=json.dumps(payload),
                                content_type="application/json")

    def test_index_and_health(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("NUMA".encode(), resp.data)
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.get_json()["ok"])

    def test_full_release_flow_over_http(self):
        r = self.post_json("/api/orders", {
            "cores": 2, "hugepages": 2, "vf": True,
            "policy": "reserve_first", "hold_receipt": True})
        self.assertEqual(r.status_code, 201, r.data)
        o1 = r.get_json()["order"]
        self.assertEqual(o1["status"], "waiting_receipt")
        rid = o1["receipt_id"]

        r2 = self.post_json("/api/orders", {
            "cores": 2, "hugepages": 2, "vf": False,
            "policy": "reserve_first"})
        o2 = r2.get_json()["order"]
        self.assertEqual(o2["status"], "failed")

        rr = self.client.post(f"/api/receipts/{rid}/release", json={})
        self.assertEqual(rr.status_code, 200, rr.data)
        self.assertEqual(rr.get_json()["order"]["status"], "admitted")

        state = self.client.get("/api/state").get_json()
        z0 = state["zones"][0]
        self.assertEqual(z0["free"], {"cores": 0, "hugepages": 0, "vf": 0})
        self.assertEqual(state["zones"][1]["free"],
                         {"cores": 2, "hugepages": 0, "vf": 0})

    def test_reject_flow_and_rollback_over_http(self):
        r = self.post_json("/api/orders", {
            "cores": 2, "hugepages": 2, "vf": True, "hold_receipt": True})
        rid = r.get_json()["order"]["receipt_id"]
        rr = self.client.post(f"/api/receipts/{rid}/reject", json={})
        self.assertEqual(rr.status_code, 200)
        self.assertEqual(rr.get_json()["order"]["status"], "receipt_rejected")
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["zones"][0]["free"],
                         {"cores": 2, "hugepages": 2, "vf": 1})
        vf_actions = [(e["order_id"], e["action"]) for e in state["vf_ledger"]]
        self.assertIn(("O1", "claim"), vf_actions)
        self.assertIn(("O1", "return"), vf_actions)

    def test_error_codes(self):
        r = self.post_json("/api/orders", {"cores": 0, "hugepages": 0, "vf": False})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/receipts/NOPE/release", json={})
        self.assertEqual(r.status_code, 404)

        r = self.post_json("/api/orders", {
            "cores": 1, "hugepages": 0, "vf": True, "hold_receipt": True})
        rid = r.get_json()["order"]["receipt_id"]
        self.client.post(f"/api/receipts/{rid}/release", json={})
        again = self.client.post(f"/api/receipts/{rid}/reject", json={})
        self.assertEqual(again.status_code, 409)

    def test_reset_with_custom_zones(self):
        r = self.client.post("/api/reset", json={"zones": [
            {"cores": 4, "hugepages": 8, "vf": 0},
            {"cores": 4, "hugepages": 0, "vf": 3},
        ]})
        self.assertEqual(r.status_code, 200)
        state = r.get_json()["state"]
        self.assertEqual(state["config"][0]["hugepages"], 8)
        bad = self.client.post("/api/reset", json={"zones": [{"cores": 1}]})
        self.assertEqual(bad.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
