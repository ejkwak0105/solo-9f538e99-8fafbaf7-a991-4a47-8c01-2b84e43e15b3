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


class ReclaimHttpTests(unittest.TestCase):
    """停机回收相关的 HTTP 路由与状态码。"""

    def setUp(self):
        self.client = app.test_client()
        self.client.post("/api/reset", json={})

    def post_json(self, path, payload=None):
        return self.client.post(path, data=json.dumps(payload or {}),
                                content_type="application/json")

    def state(self):
        return self.client.get("/api/state").get_json()

    def _admitted(self, payload):
        r = self.post_json("/api/orders", payload)
        order = r.get_json()["order"]
        if order["receipt_id"]:
            rr = self.post_json(f"/api/receipts/{order['receipt_id']}/release")
            order = rr.get_json()["order"]
        return order

    def test_no_vf_downtime_over_http(self):
        order = self._admitted({"cores": 2, "hugepages": 2, "vf": False})
        self.assertEqual(order["status"], "admitted")
        r = self.post_json(f"/api/orders/{order['id']}/downtime", {"reclaim_style": "stop_first"})
        self.assertEqual(r.status_code, 200, r.data)
        view = r.get_json()["order"]
        self.assertEqual(view["status"], "reclaimed")
        self.assertFalse(view["holds_resources"])
        self.assertEqual(self.state()["zones"][0]["free"],
                         {"cores": 2, "hugepages": 2, "vf": 1})

    def test_vf_unbind_failure_retry_over_http(self):
        self.client.post("/api/reset", json={"zones": [
            {"cores": 4, "hugepages": 4, "vf": 1},
            {"cores": 2, "hugepages": 0, "vf": 0},
        ]})
        order = self._admitted({"cores": 2, "hugepages": 2, "vf": True, "hold_receipt": True})
        r = self.post_json(f"/api/orders/{order['id']}/downtime", {})
        self.assertEqual(r.status_code, 200)
        view = r.get_json()["order"]
        self.assertEqual(view["status"], "unbinding")
        rid = view["reclaim"]["last_attempt"]["receipt_id"]

        # 解绑失败
        rj = self.post_json(f"/api/receipts/{rid}/reject")
        self.assertEqual(rj.status_code, 200)
        self.assertEqual(rj.get_json()["order"]["status"], "unbind_failed")
        self.assertEqual(self.state()["zones"][0]["free"]["vf"], 0)

        # 重试
        rr = self.post_json(f"/api/orders/{order['id']}/unbind-retry")
        self.assertEqual(rr.status_code, 200)
        new_rid = rr.get_json()["order"]["reclaim"]["last_attempt"]["receipt_id"]
        self.assertNotEqual(new_rid, rid)

        # 旧回执重送 → 409 且不归还
        stale = self.post_json(f"/api/receipts/{rid}/release")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.state()["zones"][0]["free"]["vf"], 0)

        # 新回执成功 → 回收完成
        done = self.post_json(f"/api/receipts/{new_rid}/release")
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.get_json()["order"]["status"], "reclaimed")
        self.assertEqual(self.state()["zones"][0]["free"],
                         {"cores": 4, "hugepages": 4, "vf": 1})

    def test_downtime_error_codes(self):
        r = self.post_json("/api/orders/NOPE/downtime")
        self.assertEqual(r.status_code, 404)
        r = self.post_json("/api/orders/O1/downtime")   # O1 不存在
        self.assertEqual(r.status_code, 404)
        w = self.post_json("/api/orders", {
            "cores": 2, "hugepages": 2, "vf": True, "hold_receipt": True}).get_json()["order"]
        r = self.post_json(f"/api/orders/{w['id']}/downtime")  # 还在等回执
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.post_json("/api/orders/NOPE/unbind-retry").status_code, 404)
        self.assertEqual(self.post_json(
            f"/api/orders/{w['id']}/downtime", {"reclaim_style": "bad"}).status_code, 400)

    def test_state_exposes_holds_and_unbind_receipts(self):
        self.client.post("/api/reset", json={"zones": [
            {"cores": 4, "hugepages": 4, "vf": 1},
            {"cores": 2, "hugepages": 0, "vf": 0},
        ]})
        order = self._admitted({"cores": 2, "hugepages": 2, "vf": True, "hold_receipt": True})
        r = self.post_json(f"/api/orders/{order['id']}/downtime", {})
        view = r.get_json()["order"]
        self.assertEqual(view["holds"], {"cores": 0, "hugepages": 0, "vf": 1})
        rid = view["reclaim"]["last_attempt"]["receipt_id"]
        receipts = self.state()["receipts"]
        receipt = next(x for x in receipts if x["id"] == rid)
        self.assertEqual(receipt["kind"], "unbind")
        self.assertEqual(receipt["vf_ids"], ["numa0-vf0"])
