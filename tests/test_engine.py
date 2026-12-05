"""NumaDrillEngine 单元测试：题面两个分支、回滚、同区约束、策略对照、并发不变量。

运行：cd /workspace && python3 -m unittest discover -s tests -v
"""

import threading
import unittest

from app.numa_engine import (
    ConflictError,
    NumaDrillEngine,
    NotFoundError,
    ValidationError,
    STATUS_ADMITTED,
    STATUS_FAILED,
    STATUS_RECEIPT_REJECTED,
    STATUS_RECLAIMED,
    STATUS_UNBIND_FAILED,
    STATUS_UNBINDING,
    STATUS_WAITING,
    RECEIPT_APPROVED,
    RECEIPT_HELD,
    POLICY_AFTER_RECEIPT,
    POLICY_RESERVE_FIRST,
)


def free(engine, z):
    return engine._free_counts(engine.zones[z])


class EngineDrillTests(unittest.TestCase):
    def setUp(self):
        self.engine = NumaDrillEngine()

    # --------------------------------------------------------- 样例库存
    def test_default_inventory_matches_script(self):
        z0, z1 = self.engine.zones
        self.assertEqual((z0["cores_total"], z0["hp_total"], z0["vf_total"]), (2, 2, 1))
        self.assertEqual((z1["cores_total"], z1["hp_total"], z1["vf_total"]), (2, 0, 0))
        self.assertEqual(free(self.engine, 0), {"cores": 2, "hugepages": 2, "vf": 1})
        self.assertEqual(free(self.engine, 1), {"cores": 2, "hugepages": 0, "vf": 0})

    # --------------------------------------------- 题面主剧本：放行分支
    def test_script_release_branch(self):
        e = self.engine
        o1 = e.submit_order(2, 2, 1, POLICY_RESERVE_FIRST, hold_receipt=True)
        self.assertEqual(o1["status"], STATUS_WAITING)
        self.assertEqual(o1["zone"], 0)
        self.assertEqual(o1["receipt_id"], "R1")
        self.assertEqual(free(e, 0), {"cores": 0, "hugepages": 0, "vf": 0})
        self.assertEqual(free(e, 1), {"cores": 2, "hugepages": 0, "vf": 0})

        # 第二单：同样核/大页、无 VF —— 必须办结且失败（单区不够）
        o2 = e.submit_order(2, 2, 0, POLICY_RESERVE_FIRST, hold_receipt=False)
        self.assertEqual(o2["status"], STATUS_FAILED)
        self.assertIsNone(o2["zone"])
        self.assertEqual(o2["resources"], [])
        self.assertIn("NUMA0", o2["reason"])
        self.assertIn("NUMA1", o2["reason"])

        # O1 未被 O2 影响
        self.assertEqual(e.orders["O1"]["status"], STATUS_WAITING)

        order, receipt = e.resolve_receipt("R1", "release")
        self.assertEqual(order["status"], STATUS_ADMITTED)
        self.assertEqual(receipt["status"], "approved")
        self.assertEqual(free(e, 0), {"cores": 0, "hugepages": 0, "vf": 0})
        self.assertEqual(free(e, 1), {"cores": 2, "hugepages": 0, "vf": 0})

        owned = sorted(r["id"] for r in order["resources"])
        self.assertEqual(owned, ["numa0-core0", "numa0-core1",
                                  "numa0-hp0", "numa0-hp1", "numa0-vf0"])
        self.assertTrue(all(r["phase"] == "allocated" for r in order["resources"]))

        vf = [ev for ev in e.ledger if ev["kind"] == "vf" and ev["order_id"] == "O1"]
        actions = [(ev["action"], ev["resource_id"]) for ev in vf]
        self.assertIn(("claim", "numa0-vf0"), actions)
        self.assertIn(("confirm", "numa0-vf0"), actions)
        self.assertFalse(any(a == "return" for a, _ in actions))

        # 重复放行 → 冲突
        with self.assertRaises(ConflictError):
            e.resolve_receipt("R1", "release")

    # --------------------------------------------- 题面主剧本：拒绝分支
    def test_script_reject_branch_rolls_back_everything(self):
        e = self.engine
        o1 = e.submit_order(2, 2, 1, POLICY_RESERVE_FIRST, hold_receipt=True)
        o2 = e.submit_order(2, 2, 0, POLICY_RESERVE_FIRST, hold_receipt=False)
        self.assertEqual(o2["status"], STATUS_FAILED)

        order, receipt = e.resolve_receipt(o1["receipt_id"], "reject")
        self.assertEqual(order["status"], STATUS_RECEIPT_REJECTED)
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(order["resources"], [])
        # 余量完全恢复
        self.assertEqual(free(e, 0), {"cores": 2, "hugepages": 2, "vf": 1})
        self.assertEqual(free(e, 1), {"cores": 2, "hugepages": 0, "vf": 0})
        # owner 表全部清空
        self.assertTrue(all(owner is None for owner in e.owners.values()))
        # VF 领还配对
        vf = [ev for ev in e.ledger if ev["kind"] == "vf" and ev["order_id"] == "O1"]
        self.assertIn(("claim", "numa0-vf0"), [(x["action"], x["resource_id"]) for x in vf])
        self.assertIn(("return", "numa0-vf0"), [(x["action"], x["resource_id"]) for x in vf])
        # 重复拒绝 → 冲突
        with self.assertRaises(ConflictError):
            e.resolve_receipt("R1", "reject")

    # --------------------------------------------- 总量够但单区不够
    def test_total_sufficient_but_single_zone_insufficient(self):
        e = self.engine
        o = e.submit_order(3, 0, 0)
        self.assertEqual(o["status"], STATUS_FAILED)
        self.assertIsNone(o["zone"])
        self.assertIn("没有任何一个 NUMA 区", o["reason"])
        # 库存原样
        self.assertEqual(free(e, 0)["cores"], 2)
        self.assertEqual(free(e, 1)["cores"], 2)

        # 同区可满足的小申请正常准入
        ok = e.submit_order(2, 1, 0)
        self.assertEqual(ok["status"], STATUS_ADMITTED)
        self.assertEqual(ok["zone"], 0)

    # --------------------------------------------- after_receipt 对照
    def test_after_receipt_defers_cpu_hugepages(self):
        e = self.engine
        o1 = e.submit_order(2, 2, 1, POLICY_AFTER_RECEIPT, hold_receipt=True)
        # 等待期：核/大页没扣，VF 已预留
        self.assertEqual(free(e, 0), {"cores": 2, "hugepages": 2, "vf": 0})
        self.assertEqual(o1["status"], STATUS_WAITING)
        self.assertEqual([r["kind"] for r in o1["resources"]], ["vf"])

        # O2 无 VF，先预留 → 抢到 NUMA0 的核和大页并准入
        o2 = e.submit_order(2, 2, 0, POLICY_RESERVE_FIRST)
        self.assertEqual(o2["status"], STATUS_ADMITTED)
        self.assertEqual(o2["zone"], 0)

        # 放行 O1：核/页已无 → 失败并回滚 VF
        o1f, _ = e.resolve_receipt("R1", "release")
        self.assertEqual(o1f["status"], STATUS_FAILED)
        self.assertEqual(o1f["resources"], [])
        self.assertEqual(free(e, 0), {"cores": 0, "hugepages": 0, "vf": 1})
        vf = [ev for ev in e.ledger if ev["kind"] == "vf" and ev["order_id"] == "O1"]
        self.assertTrue(any(x["action"] == "claim" for x in vf))
        self.assertTrue(any(x["action"] == "return" for x in vf))

    def test_after_receipt_happy_path_without_contention(self):
        e = self.engine
        o1 = e.submit_order(2, 2, 1, POLICY_AFTER_RECEIPT, hold_receipt=True)
        o1f, _ = e.resolve_receipt(o1["receipt_id"], "release")
        self.assertEqual(o1f["status"], STATUS_ADMITTED)
        self.assertEqual(free(e, 0), {"cores": 0, "hugepages": 0, "vf": 0})

    def test_vf_order_without_hold_auto_admits(self):
        e = self.engine
        o = e.submit_order(1, 1, 1, POLICY_RESERVE_FIRST, hold_receipt=False)
        self.assertEqual(o["status"], STATUS_ADMITTED)
        self.assertEqual(e.receipts["R1"]["status"], "approved")

    # --------------------------------------------- 输入与异常
    def test_invalid_inputs(self):
        e = self.engine
        for kwargs in (
            dict(cores=0, hugepages=0, vf=0),
            dict(cores=2, hugepages=-1, vf=0),
            dict(cores=2, hugepages=0, vf=2),
            dict(cores="x", hugepages=0, vf=0),
        ):
            with self.assertRaises(ValidationError):
                e.submit_order(**kwargs)
        with self.assertRaises(ValidationError):
            e.submit_order(1, 0, 0, policy="nope")
        with self.assertRaises(NotFoundError):
            e.resolve_receipt("R999", "release")

    def test_custom_config_reset(self):
        e = self.engine
        e.reset([
            {"cores": 4, "hugepages": 4, "vf": 0},
            {"cores": 4, "hugepages": 0, "vf": 2},
        ])
        self.assertEqual(len(e.zones), 2)
        # 4 核申请：两区都能满足 → 选 NUMA0
        o = e.submit_order(4, 4, 0)
        self.assertEqual(o["status"], STATUS_ADMITTED)
        self.assertEqual(o["zone"], 0)
        # VF 只在 NUMA1：VF 申请会选 NUMA1
        v = e.submit_order(1, 0, 1)
        self.assertEqual(v["zone"], 1)
        self.assertEqual(free(e, 1)["vf"], 1)
        with self.assertRaises(ValidationError):
            e.reset([{"cores": 1}, {"cores": 1}, {"cores": 1}])

    # --------------------------------------------- 并发抢占不变量
    def test_concurrent_submissions_never_double_allocate(self):
        e = NumaDrillEngine()  # 默认样例
        outcomes = []
        lock = threading.Lock()

        def worker(idx):
            # 混合需求：大部分小申请，偶尔大申请
            if idx % 5 == 0:
                payload = dict(cores=2, hugepages=2, vf=1,
                                policy=POLICY_RESERVE_FIRST, hold_receipt=True)
            elif idx % 3 == 0:
                payload = dict(cores=2, hugepages=2, vf=0,
                                policy=POLICY_RESERVE_FIRST, hold_receipt=False)
            else:
                payload = dict(cores=1, hugepages=1, vf=0,
                                policy=POLICY_RESERVE_FIRST, hold_receipt=False)
            order = e.submit_order(**payload)
            # 对扣住的回执随机放行/拒绝
            if order["receipt_id"] and e.receipts[order["receipt_id"]]["status"] == RECEIPT_HELD:
                try:
                    e.resolve_receipt(order["receipt_id"], "release" if idx % 2 else "reject")
                except ConflictError:
                    pass
            with lock:
                outcomes.append(order["id"])

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        snap = e.snapshot()
        # 不变量 1：每个资源 owner 至多一个订单（owners map 天然保证），且 owner 引用存在
        for rid, owner in e.owners.items():
            if owner is not None:
                self.assertIn(owner, e.orders)
        # 不变量 2：各区余量 + 被占用数 == 总量
        for z in snap["zones"]:
            for kind, total_key, free_key in (
                ("cores", "cores", "cores"),
                ("hugepages", "hugepages", "hugepages"),
                ("vf", "vf", "vf"),
            ):
                total = z["totals"][kind]
                occupied = sum(1 for r in z["resources"][kind] if r["owner"])
                self.assertEqual(z["free"][free_key] + occupied, total)
        # 不变量 3：每个准入单的资源都在同一区且 owner 是自己
        for o in snap["orders"]:
            zones_used = {r["zone"] for r in o["resources"]}
            self.assertLessEqual(len(zones_used), 1)
            for r in o["resources"]:
                self.assertEqual(e.owners[r["id"]], o["id"])
            if o["status"] == STATUS_ADMITTED:
                self.assertTrue(o["resources"])
        # 所有 40 单都有终态（扣住回执都被 worker 处理了）
        terminal = {o["status"] for o in snap["orders"]}
        self.assertTrue(terminal.issubset(
            {STATUS_ADMITTED, STATUS_FAILED, STATUS_RECEIPT_REJECTED, STATUS_WAITING}))
        # 不应有遗留 waiting（所有 held 都被 resolve）
        self.assertFalse(any(o["status"] == STATUS_WAITING for o in snap["orders"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)


class ReclaimTests(unittest.TestCase):
    """压测后停机回收：无 VF 即还、VF 解绑成功/失败/重试、旧回执、重送不让资源改主。"""

    def setUp(self):
        self.engine = NumaDrillEngine()

    def _admitted_vf(self, cores=2, hugepages=2):
        o = self.engine.submit_order(cores, hugepages, 1, POLICY_RESERVE_FIRST, hold_receipt=True)
        self.assertEqual(o["status"], STATUS_WAITING)
        order, _ = self.engine.resolve_receipt(o["receipt_id"], "release")
        self.assertEqual(order["status"], STATUS_ADMITTED)
        return order

    def test_no_vf_stop_releases_cores_and_hugepages_immediately(self):
        e = self.engine
        o = e.submit_order(2, 2, 0, POLICY_RESERVE_FIRST, hold_receipt=False)
        self.assertEqual(o["status"], STATUS_ADMITTED)
        done = e.confirm_downtime(o["id"])
        self.assertEqual(done["status"], STATUS_RECLAIMED)
        self.assertEqual(done["resources"], [])
        self.assertEqual(done["holds"], {"cores": 0, "hugepages": 0, "vf": 0})
        self.assertEqual(done["reclaim"]["released"], {"cores": 2, "hugepages": 2, "vf": 0})
        self.assertIsNotNone(done["reclaim"]["completed_at"])
        self.assertEqual(free(e, 0), {"cores": 2, "hugepages": 2, "vf": 1})
        # 已回收的订单不能再确认停机
        with self.assertRaises(ConflictError):
            e.confirm_downtime(o["id"])

    def test_vf_unbind_success_releases_after_receipt(self):
        e = self.engine
        o = self._admitted_vf()
        view = e.confirm_downtime(o["id"], reclaim_style="stop_first")
        self.assertEqual(view["status"], STATUS_UNBINDING)
        self.assertEqual(view["holds"], {"cores": 0, "hugepages": 0, "vf": 1})
        self.assertEqual(view["reclaim"]["released"], {"cores": 2, "hugepages": 2, "vf": 0})
        rid = view["reclaim"]["last_attempt"]["receipt_id"]
        self.assertEqual(e.receipts[rid]["kind"], "unbind")
        # 解绑成功前，其他申请照常办结
        other = e.submit_order(2, 0, 0, POLICY_RESERVE_FIRST, hold_receipt=False)
        self.assertEqual(other["status"], STATUS_ADMITTED)
        final, receipt = e.resolve_receipt(rid, "release")
        self.assertEqual(final["status"], STATUS_RECLAIMED)
        self.assertEqual(receipt["status"], RECEIPT_APPROVED)
        self.assertEqual(final["reclaim"]["released"], {"cores": 2, "hugepages": 2, "vf": 1})
        self.assertEqual(free(e, 0)["vf"], 1)
        self.assertEqual(final["holds"], {"cores": 0, "hugepages": 0, "vf": 0})

    def test_with_unbind_style_releases_everything_on_success(self):
        e = self.engine
        o = self._admitted_vf(cores=1, hugepages=1)
        view = e.confirm_downtime(o["id"], reclaim_style="with_unbind")
        self.assertEqual(view["status"], STATUS_UNBINDING)
        self.assertEqual(view["holds"], {"cores": 1, "hugepages": 1, "vf": 1})
        self.assertIsNone(view["reclaim"]["cpu_hp_released_at"])
        rid = view["reclaim"]["last_attempt"]["receipt_id"]
        final, _ = e.resolve_receipt(rid, "release")
        self.assertEqual(final["status"], STATUS_RECLAIMED)
        self.assertEqual(final["reclaim"]["released"], {"cores": 1, "hugepages": 1, "vf": 1})
        self.assertEqual(free(e, 0), {"cores": 2, "hugepages": 2, "vf": 1})

    def test_vf_unbind_failure_retry_and_stale_receipt(self):
        e = self.engine
        o = self._admitted_vf()
        view = e.confirm_downtime(o["id"])
        rid1 = view["reclaim"]["last_attempt"]["receipt_id"]
        failed, _ = e.resolve_receipt(rid1, "reject")
        self.assertEqual(failed["status"], STATUS_UNBIND_FAILED)
        self.assertEqual(failed["holds"], {"cores": 0, "hugepages": 0, "vf": 1})
        self.assertEqual(free(e, 0)["vf"], 0)
        self.assertIn("可重试", failed["reason"])
        # 重试 → 新回执、旧回执作废
        retried = e.retry_unbind(o["id"])
        rid2 = retried["reclaim"]["last_attempt"]["receipt_id"]
        self.assertEqual(retried["status"], STATUS_UNBINDING)
        self.assertNotEqual(rid2, rid1)
        self.assertEqual(e.receipts[rid1]["status"], "stale")
        # 旧回执（成功）重送：忽略，不多记归还
        with self.assertRaises(ConflictError):
            e.resolve_receipt(rid1, "release")
        self.assertEqual(e.orders[o["id"]]["reclaim"]["stray_receipts_ignored"], 1)
        self.assertEqual(free(e, 0)["vf"], 0)
        self.assertEqual(e._public_order(e.orders[o["id"]])["holds"]["vf"], 1)
        # 旧回执（失败）重送同样被忽略
        with self.assertRaises(ConflictError):
            e.resolve_receipt(rid1, "reject")
        # 新回执成功 → 回收完成
        final, _ = e.resolve_receipt(rid2, "release")
        self.assertEqual(final["status"], STATUS_RECLAIMED)
        self.assertEqual(free(e, 0)["vf"], 1)
        self.assertEqual(e.orders[o["id"]]["reclaim"]["released"]["vf"], 1)

    def test_new_order_during_failed_unbind_and_replay_safety(self):
        e = self.engine
        e.reset([{"cores": 4, "hugepages": 4, "vf": 1},
                 {"cores": 2, "hugepages": 0, "vf": 0}])
        o = self._admitted_vf()
        view = e.confirm_downtime(o["id"])
        rid = view["reclaim"]["last_attempt"]["receipt_id"]
        e.resolve_receipt(rid, "reject")  # 解绑失败，VF 仍归原单
        # 新申请在等待期间照常办结；VF 被占用时带 VF 申请失败
        denied = e.submit_order(1, 1, 1, POLICY_RESERVE_FIRST, hold_receipt=True)
        self.assertEqual(denied["status"], STATUS_FAILED)
        other = e.submit_order(2, 2, 0, POLICY_RESERVE_FIRST, hold_receipt=False)
        self.assertEqual(other["status"], STATUS_ADMITTED)
        # 重试解绑并成功 → VF 回到空闲池，新单可再领
        e.retry_unbind(o["id"])
        rid2 = e.orders[o["id"]]["reclaim"]["last_attempt"]["receipt_id"]
        e.resolve_receipt(rid2, "release")
        new_vf = e.submit_order(1, 1, 1, POLICY_RESERVE_FIRST, hold_receipt=True)
        self.assertEqual(new_vf["status"], STATUS_WAITING)
        new_vf, _ = e.resolve_receipt(new_vf["receipt_id"], "release")
        self.assertEqual(new_vf["status"], STATUS_ADMITTED)
        # 旧分配回执重送不能动新单的 VF
        with self.assertRaises(ConflictError):
            e.resolve_receipt(o["receipt_id"], "reject")
        self.assertEqual(e.owners["numa0-vf0"], new_vf["id"])
        self.assertEqual(e.orders[new_vf["id"]]["resources"][0]["id"], "numa0-vf0")
        # 原单的旧解绑回执同样不能再改任何资源
        with self.assertRaises(ConflictError):
            e.resolve_receipt(rid, "release")
        self.assertEqual(e.owners["numa0-vf0"], new_vf["id"])

    def test_unbind_receipt_requires_active_order(self):
        e = self.engine
        with self.assertRaises(NotFoundError):
            e.confirm_downtime("NOPE")
        # 未准入的单不能确认停机
        w = e.submit_order(2, 2, 1, POLICY_RESERVE_FIRST, hold_receipt=True)
        with self.assertRaises(ConflictError):
            e.confirm_downtime(w["id"])
        # 非法回收方式（扩大库存，避免第一单占满 NUMA0）
        e.reset([{"cores": 4, "hugepages": 4, "vf": 1},
                 {"cores": 2, "hugepages": 0, "vf": 0}])
        o = self._admitted_vf()
        with self.assertRaises(ValidationError):
            e.confirm_downtime(o["id"], reclaim_style="whatever")

    def test_concurrent_downtime_no_double_release(self):
        e = NumaDrillEngine()
        o = e.submit_order(2, 2, 1, POLICY_RESERVE_FIRST, hold_receipt=True)
        e.resolve_receipt(o["receipt_id"], "release")
        results = []
        lock = threading.Lock()

        def worker(i):
            try:
                view = e.confirm_downtime(o["id"], reclaim_style="stop_first")
                with lock:
                    results.append(view["status"])
            except ConflictError:
                with lock:
                    results.append("conflict")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("unbinding"), 1)
        self.assertEqual(results.count("conflict"), 19)
        self.assertEqual(e.orders[o["id"]]["reclaim"]["released"]["cores"], 2)
        self.assertEqual(e.orders[o["id"]]["reclaim"]["released"]["hugepages"], 2)
        self.assertEqual(e.orders[o["id"]]["reclaim"]["released"]["vf"], 0)
