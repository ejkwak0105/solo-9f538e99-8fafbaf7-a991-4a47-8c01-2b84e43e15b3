"""双 NUMA 节点低延迟收包 Pod 准入演练引擎（纯内存、线程安全）。

模拟一台 Kubernetes 节点，含两个 NUMA 区：

* 每个区有若干“独占 CPU 核”和若干大页（HugePages）；
* 全节点只有少量网卡 VF（SR-IOV 虚拟功能），且 VF 与大页可能只在某一个区；
* 一个 Pod 单要求的 核 / 大页 / VF 必须在【同一个 NUMA 区】内全部领齐才算准入；
* 每一份资源都有具体 ID 和 owner，owner 非空即被占用——已分配或预留的资源不能重领；
* VF 由“模拟设备插件”出具分配回执，回执可以被扣住（held），随后由演练操作放行
  （approved）或拒绝（rejected）；扣回执期间引擎不阻塞，其他申请照常办结；
* CPU/大页支持两种时机：
    - reserve_first   ：提交即先在同区预留（默认，演练剧本使用）；
    - after_receipt   ：回执放行后才分配核/大页；
* 任何失败路径（单区容量不足、回执被拒、回执放行时资源已被其他单拿走）都会把
  本单已经领取/预留的资源全部归还，并在台账中留下 VF 领/还记录。

所有公开方法在同一把可重入锁内完成“检查 + 占用 + 记账”，Flask 多线程 / gunicorn
多线程下安全。状态只存于进程内存，重置即恢复样例节点。
"""

from __future__ import annotations

import copy
import threading
from datetime import datetime

# ---- 订单状态 ----
STATUS_WAITING = "waiting_receipt"      # 已受理，等待设备插件回执
STATUS_ADMITTED = "admitted"            # 同区资源领齐，已准入（验收/压测阶段）
STATUS_RECEIPT_REJECTED = "receipt_rejected"  # 回执被拒绝，已回滚（终态）
STATUS_FAILED = "failed"               # 资源/同区约束不满足，已回滚（终态）

# ---- 准入后的停机回收状态 ----
STATUS_UNBINDING = "unbinding"          # 已确认停机，核/大页已归还，等待设备插件解绑 VF
STATUS_UNBIND_FAILED = "unbind_failed"  # 设备插件解绑失败，VF 仍归本单，可重试
STATUS_RECLAIMED = "reclaimed"          # 本单全部资源已归还，回收完成（终态）

STATUS_TEXT = {
    STATUS_WAITING: "等待设备插件回执",
    STATUS_ADMITTED: "已准入",
    STATUS_RECEIPT_REJECTED: "回执被拒·资源已归还",
    STATUS_FAILED: "分配失败·资源已归还",
    STATUS_UNBINDING: "已停机·等待 VF 解绑",
    STATUS_UNBIND_FAILED: "解绑失败·VF 仍占用",
    STATUS_RECLAIMED: "回收完成",
}

TERMINAL_STATUSES = {STATUS_RECEIPT_REJECTED, STATUS_FAILED, STATUS_RECLAIMED}

# ---- 回执状态 ----
RECEIPT_HELD = "held"
RECEIPT_APPROVED = "approved"
RECEIPT_REJECTED = "rejected"
RECEIPT_STALE = "stale"    # 解绑重试后，旧解绑回执作废（结果不再生效但保留可审计）

# ---- 回执类型 ----
RECEIPT_KIND_ALLOC = "alloc"      # 分配回执（提交带 VF 的申请时生成）
RECEIPT_KIND_UNBIND = "unbind"    # 解绑回执（压测结束后回收 VF 时生成）

# ---- 停机回收方式（二选一）----
RECLAIM_STYLE_STOP_FIRST = "stop_first"   # 确认停机即归还核/大页；VF 等解绑成功再还
RECLAIM_STYLE_WITH_UNBIND = "with_unbind"  # 核/大页与 VF 一起等到解绑成功后再归还
RECLAIM_STYLES = {
    RECLAIM_STYLE_STOP_FIRST: "停机即还核/大页（默认）",
    RECLAIM_STYLE_WITH_UNBIND: "解绑成功后一起归还",
}

# 可以发起停机回收的状态：仅「已准入、尚未开始回收」
AVAILABLE_FOR_DOWNTIME = {STATUS_ADMITTED}

RECEIPT_TEXT = {
    RECEIPT_HELD: "扣住中",
    RECEIPT_APPROVED: "已放行",
    RECEIPT_REJECTED: "已拒绝",
    RECEIPT_STALE: "已作废（重试后不生效）",
}

# ---- 核/大页分配时机 ----
POLICY_RESERVE_FIRST = "reserve_first"
POLICY_AFTER_RECEIPT = "after_receipt"

POLICY_TEXT = {
    POLICY_RESERVE_FIRST: "先预留：提交即占核/大页",
    POLICY_AFTER_RECEIPT: "回执后分配：放行再分核/大页",
}

KIND_CORES = "cores"
KIND_HP = "hugepages"
KIND_VF = "vf"
KIND_LABEL = {
    KIND_CORES: "独占核",
    KIND_HP: "大页",
    KIND_VF: "网卡VF",
}

# 样例节点：两区各 2 核；全节点仅 2 个大页、1 个 VF，且都在 NUMA0。
DEFAULT_ZONES = [
    {"index": 0, "cores": 2, "hugepages": 2, "vf": 1},
    {"index": 1, "cores": 2, "hugepages": 0, "vf": 0},
]

MAX_CORES_PER_ZONE = 128
MAX_HP_PER_ZONE = 4096
MAX_VF_PER_ZONE = 64
MAX_ORDER_CORES = 64
MAX_ORDER_HP = 1024


class EngineError(Exception):
    """引擎基础异常。"""


class ValidationError(EngineError):
    """入参不合法（HTTP 400）。"""


class NotFoundError(EngineError):
    """资源/回执不存在（HTTP 404）。"""


class ConflictError(EngineError):
    """当前状态不允许该操作，例如对已处理的回执再次放行（HTTP 409）。"""


def _now() -> str:
    """本地时区的秒级时间戳，仅用于演练展示。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _as_int(value, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):  # bool 是 int 子类，先排除歧义
        value = int(value)
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{name}必须是整数，收到：{value!r}") from exc
    if result < minimum or result > maximum:
        raise ValidationError(f"{name}需在 {minimum}..{maximum} 之间，收到：{result}")
    return result


def normalize_config(config) -> list[dict]:
    """校验并标准化节点配置；None 表示使用样例默认值。"""
    if config is None:
        return copy.deepcopy(DEFAULT_ZONES)
    if isinstance(config, dict):
        config = config.get("zones")
    if not isinstance(config, list) or len(config) != 2:
        raise ValidationError("节点配置必须包含恰好 2 个 NUMA 区：{zones: [...]}")
    zones: list[dict] = []
    for i, raw in enumerate(config):
        if not isinstance(raw, dict):
            raise ValidationError(f"第 {i} 个区配置必须是对象")
        zones.append({
            "index": i,
            "cores": _as_int(raw.get("cores", 2), f"NUMA{i} 核数", 0, MAX_CORES_PER_ZONE),
            "hugepages": _as_int(raw.get("hugepages", 0), f"NUMA{i} 大页数", 0, MAX_HP_PER_ZONE),
            "vf": _as_int(raw.get("vf", 0), f"NUMA{i} VF 数", 0, MAX_VF_PER_ZONE),
        })
    return zones


class NumaDrillEngine:
    """双 NUMA 准入演练引擎。一个进程一个实例，状态全在内存。"""

    def __init__(self, config=None):
        self._lock = threading.RLock()
        self.reset(config)

    # ------------------------------------------------------------------ 重置
    def reset(self, config=None) -> None:
        """清空所有订单/回执/台账，按给定配置（默认样例）重建节点。"""
        with self._lock:
            zones_cfg = normalize_config(config)
            self.config = copy.deepcopy(zones_cfg)
            self.zones: list[dict] = []
            self.owners: dict[str, str | None] = {}
            for zcfg in zones_cfg:
                idx = zcfg["index"]
                zone = {
                    "index": idx,
                    "name": f"NUMA{idx}",
                    "cores_total": zcfg["cores"],
                    "hp_total": zcfg["hugepages"],
                    "vf_total": zcfg["vf"],
                    "core_ids": [f"numa{idx}-core{c}" for c in range(zcfg["cores"])],
                    "hp_ids": [f"numa{idx}-hp{p}" for p in range(zcfg["hugepages"])],
                    "vf_ids": [f"numa{idx}-vf{v}" for v in range(zcfg["vf"])],
                }
                self.zones.append(zone)
                for rid in zone["core_ids"] + zone["hp_ids"] + zone["vf_ids"]:
                    self.owners[rid] = None

            self.orders: dict[str, dict] = {}
            self.receipts: dict[str, dict] = {}
            self.ledger: list[dict] = []
            self._order_seq = 0
            self._receipt_seq = 0
            self._event_seq = 0
            self.reset_count = getattr(self, "reset_count", 0) + 1

            totals = "；".join(
                f"NUMA{z['index']}：{z['cores_total']}核/{z['hp_total']}大页/{z['vf_total']}VF"
                for z in self.zones
            )
            self._event(
                order_id=None, kind="system", resource_id=None, zone=None,
                action="node_reset",
                detail=f"节点已重置（第 {self.reset_count} 次），样例库存：{totals}",
            )

    # ------------------------------------------------------------- 台账事件
    def _event(self, order_id, kind, resource_id, zone, action, detail="", **extra):
        """追加一条不可变台账事件（调用方须持锁）。"""
        self._event_seq += 1
        event = {
            "seq": self._event_seq,
            "ts": _now(),
            "order_id": order_id,
            "kind": kind,
            "kind_text": KIND_LABEL.get(kind, "系统"),
            "resource_id": resource_id,
            "zone": zone,
            "action": action,
            "detail": detail,
        }
        event.update(extra)
        self.ledger.append(event)
        return event

    # ------------------------------------------------------------- 库存查询
    def _free_counts(self, zone: dict) -> dict:
        return {
            KIND_CORES: sum(1 for rid in zone["core_ids"] if self.owners[rid] is None),
            KIND_HP: sum(1 for rid in zone["hp_ids"] if self.owners[rid] is None),
            KIND_VF: sum(1 for rid in zone["vf_ids"] if self.owners[rid] is None),
        }

    def _find_zone(self, demand: dict, preferred: int | None = None) -> int | None:
        """找到第一个能在单区内同时满足全部需求的区；preferred 优先（同区约束）。"""
        candidates = []
        if preferred is not None and 0 <= preferred < len(self.zones):
            candidates.append(preferred)
        candidates.extend(z["index"] for z in self.zones if z["index"] != preferred)
        for idx in candidates:
            zone = self.zones[idx]
            free = self._free_counts(zone)
            if (free[KIND_CORES] >= demand[KIND_CORES]
                    and free[KIND_HP] >= demand[KIND_HP]
                    and free[KIND_VF] >= demand[KIND_VF]):
                return idx
        return None

    def _shortage_text(self, demand: dict) -> str:
        parts = []
        for zone in self.zones:
            free = self._free_counts(zone)
            gaps = []
            if free[KIND_CORES] < demand[KIND_CORES]:
                gaps.append(f"核需{demand[KIND_CORES]}仅余{free[KIND_CORES]}")
            if free[KIND_HP] < demand[KIND_HP]:
                gaps.append(f"大页需{demand[KIND_HP]}仅余{free[KIND_HP]}")
            if free[KIND_VF] < demand[KIND_VF]:
                gaps.append(f"VF需{demand[KIND_VF]}仅余{free[KIND_VF]}")
            if gaps:
                parts.append(f"{zone['name']}（{'、'.join(gaps)}）")
            else:
                parts.append(f"{zone['name']}（可满足）")
        return "没有任何一个 NUMA 区能同时领齐全部资源；" + "；".join(parts) + "。"

    # ------------------------------------------------------------- 资源操作
    def _claim(self, order: dict, zone_idx: int, kind: str, count: int, phase: str) -> list[str]:
        """在指定区从空闲资源中认领 count 个具体 ID；调用方持锁且已做可行性检查。"""
        zone = self.zones[zone_idx]
        pool = {
            KIND_CORES: zone["core_ids"],
            KIND_HP: zone["hp_ids"],
            KIND_VF: zone["vf_ids"],
        }[kind]
        taken = [rid for rid in pool if self.owners[rid] is None][:count]
        for rid in taken:
            self.owners[rid] = order["id"]
            order["resources"].append({
                "kind": kind,
                "kind_text": KIND_LABEL[kind],
                "id": rid,
                "zone": zone_idx,
                "phase": phase,  # reserved=预留中 / allocated=已正式分配
            })
            self._event(
                order["id"], kind, rid, zone_idx, "claim",
                detail=f"领取{KIND_LABEL[kind]} {rid}（{ '预留' if phase == 'reserved' else '正式分配'}）",
                phase=phase,
            )
        return taken

    def _rollback(self, order: dict, status: str, reason: str) -> None:
        """归还本单名下全部资源（核/大页/VF，无论预留还是已分配），并置终态。"""
        for rec in list(order["resources"]):
            rid = rec["id"]
            if self.owners.get(rid) == order["id"]:
                self.owners[rid] = None
                self._event(
                    order["id"], rec["kind"], rid, rec["zone"], "return",
                    detail=f"归还{KIND_LABEL[rec['kind']]} {rid}（本单失败回滚）",
                    released_phase=rec["phase"],
                )
        order["resources"].clear()
        order["status"] = status
        order["status_text"] = STATUS_TEXT[status]
        order["reason"] = reason
        self._event(order["id"], "order", None, order.get("zone"), "rollback", detail=reason)

    def _admit(self, order: dict, reason: str) -> None:
        """同区资源领齐且回执已放行：把预留转正式并准入。"""
        for rec in order["resources"]:
            if rec["phase"] == "reserved":
                rec["phase"] = "allocated"
                self._event(
                    order["id"], rec["kind"], rec["id"], rec["zone"], "confirm",
                    detail=f"{KIND_LABEL[rec['kind']]} {rec['id']} 随准入转为正式分配",
                )
        order["status"] = STATUS_ADMITTED
        order["status_text"] = STATUS_TEXT[STATUS_ADMITTED]
        order["reason"] = reason
        order["reclaim"] = {
            "released": {"cores": 0, "hugepages": 0, "vf": 0},
            "reclaim_style": None,
            "cpu_hp_released_at": None,
            "vf_release_requested_at": None,
            "vf_released_at": None,
            "receipt_tokens": [],
            "attempts": 0,
            "last_attempt": None,
            "last_error": None,
            "unbound_by_receipt": None,
            "node_downtime_ack": False,
            "stray_receipts_ignored": 0,
            "completed_at": None,
        }
        self._event(order["id"], "order", None, order["zone"], "admit", detail=reason)

    def _allocate_cpu_hp_after_receipt(self, order: dict) -> bool:
        """after_receipt 策略在回执放行后分配核/大页；不足则回滚整单（含 VF）。"""
        zone_idx = order["zone"]
        demand = order["demand"]
        zone = self.zones[zone_idx]
        free = self._free_counts(zone)
        if free[KIND_CORES] < demand[KIND_CORES] or free[KIND_HP] < demand[KIND_HP]:
            reason = (
                f"回执放行后 {zone['name']} 核/大页余量不足"
                f"（需核 {demand[KIND_CORES]}、大页 {demand[KIND_HP]}；"
                f"余核 {free[KIND_CORES]}、余大页 {free[KIND_HP]}），"
                f"无法在同一区领齐；本单已领取的 VF 一并归还。"
            )
            self._rollback(order, STATUS_FAILED, reason)
            return False
        self._claim(order, zone_idx, KIND_CORES, demand[KIND_CORES], "allocated")
        self._claim(order, zone_idx, KIND_HP, demand[KIND_HP], "allocated")
        self._admit(
            order,
            f"回执放行后在 {zone['name']} 同区分配 {demand[KIND_CORES]} 核、"
            f"{demand[KIND_HP]} 大页，并与 VF 同区领齐，Pod 准入。",
        )
        return True

    # ------------------------------------------------------------- 订单视图
    @classmethod
    def _public_order(cls, order: dict) -> dict:
        return {
            "id": order["id"],
            "seq": order["seq"],
            "created_at": order["created_at"],
            "demand": dict(order["demand"]),
            "policy": order["policy"],
            "policy_text": POLICY_TEXT[order["policy"]],
            "hold_receipt": order["hold_receipt"],
            "status": order["status"],
            "status_text": order["status_text"],
            "zone": order["zone"],
            "reason": order["reason"],
            "receipt_id": order["receipt_id"],
            "resources": [dict(r) for r in order["resources"]],
            "holds_resources": bool(order["resources"]),
            "holds": cls._holds_summary(order),
            "reclaim": copy.deepcopy(order["reclaim"]),
        }

    @staticmethod
    def _holds_summary(order: dict) -> dict:
        """按资源类别汇总本单仍占用（owner 仍在本单）的数量。"""
        holds = {KIND_CORES: 0, KIND_HP: 0, KIND_VF: 0}
        for rec in order["resources"]:
            holds[rec["kind"]] += 1
        return holds

    @staticmethod
    def _public_receipt(receipt: dict) -> dict:
        return {
            "id": receipt["id"],
            "order_id": receipt["order_id"],
            "vf_ids": list(receipt["vf_ids"]),
            "status": receipt["status"],
            "status_text": RECEIPT_TEXT[receipt["status"]],
            "created_at": receipt["created_at"],
            "resolved_at": receipt["resolved_at"],
            "note": receipt["note"],
            "claimed_ids": list(receipt.get("claimed_ids", [])),
            "kind": receipt.get("kind", RECEIPT_KIND_ALLOC),
            "kind_text": "解绑回执" if receipt.get("kind") == RECEIPT_KIND_UNBIND else "分配回执",
        }

    # ------------------------------------------------------------- 提交申请
    def submit_order(self, cores, hugepages, vf,
                     policy: str = POLICY_RESERVE_FIRST,
                     hold_receipt: bool = False) -> dict:
        """提交一个 Pod 准入申请，返回订单视图。

        容量不足等业务失败也是正常返回（订单为终态 failed），只有入参错误抛
        ValidationError，由 HTTP 层映射为 400。
        """
        cores = _as_int(cores, "独占核数", 1, MAX_ORDER_CORES)
        hugepages = _as_int(hugepages, "大页数", 0, MAX_ORDER_HP)
        vf = _as_int(vf, "VF 数量", 0, 1)
        if policy not in POLICY_TEXT:
            raise ValidationError(f"未知分配时机策略：{policy!r}")
        hold_receipt = bool(hold_receipt) and vf > 0

        with self._lock:
            self._order_seq += 1
            oid = f"O{self._order_seq}"
            order = {
                "id": oid,
                "seq": self._order_seq,
                "created_at": _now(),
                "demand": {KIND_CORES: cores, KIND_HP: hugepages, KIND_VF: vf},
                "policy": policy,
                "hold_receipt": hold_receipt,
                "status": STATUS_WAITING,
                "status_text": STATUS_TEXT[STATUS_WAITING],
                "zone": None,
                "reason": None,
                "receipt_id": None,
                "resources": [],
                "reclaim": None,  # 准入后才会生成回收进度
            }
            self.orders[oid] = order
            self._event(
                oid, "order", None, None, "submit",
                detail=(f"提交 Pod 申请：独占核 {cores}、大页 {hugepages}、"
                        f"网卡 VF {vf}；核/大页时机={POLICY_TEXT[policy]}；"
                        f"扣住回执={'是' if hold_receipt else '否'}"),
            )

            demand = dict(order["demand"])
            zone_idx = self._find_zone(demand)
            if zone_idx is None:
                # 总量可能够但没有任何单区够；本单尚未领取任何资源，无需归还。
                reason = self._shortage_text(demand)
                order["status"] = STATUS_FAILED
                order["status_text"] = STATUS_TEXT[STATUS_FAILED]
                order["reason"] = reason
                self._event(oid, "order", None, None, "capacity_denied", detail=reason)
                return self._public_order(order)

            order["zone"] = zone_idx
            zone_name = self.zones[zone_idx]["name"]

            # 1) VF：向模拟设备插件申领并生成回执（VF 资源同时置为该单占用）。
            if vf > 0:
                vf_ids = self._claim(order, zone_idx, KIND_VF, vf, phase="reserved")
                if len(vf_ids) != vf:  # 理论不可达：检查与认领在同一把锁内
                    self._rollback(order, STATUS_FAILED, "VF 认领内部异常，已回滚本单")
                    return self._public_order(order)

                self._receipt_seq += 1
                rid = f"R{self._receipt_seq}"
                rstatus = RECEIPT_HELD if hold_receipt else RECEIPT_APPROVED
                receipt = {
                    "id": rid,
                    "order_id": oid,
                    "vf_ids": vf_ids,
                    "status": rstatus,
                    "created_at": _now(),
                    "resolved_at": None,
                    "note": ("回执已被演练台扣住，等待【放行】或【拒绝】"
                             if rstatus == RECEIPT_HELD
                             else "未设置扣住，模拟设备插件即时放行回执"),
                    "kind": RECEIPT_KIND_ALLOC,
                    "claimed_ids": [],
                }
                self.receipts[rid] = receipt
                order["receipt_id"] = rid
                self._event(
                    oid, "receipt", rid, zone_idx, "receipt_created",
                    detail=(f"模拟设备插件为 VF {','.join(vf_ids)} 出具分配回执 {rid}，"
                            f"状态={RECEIPT_TEXT[rstatus]}"),
                )

            # 2) 核/大页按策略决定时机。
            if policy == POLICY_RESERVE_FIRST:
                cids = self._claim(order, zone_idx, KIND_CORES, cores, phase="reserved")
                hids = self._claim(order, zone_idx, KIND_HP, hugepages, phase="reserved")
                if len(cids) != cores or len(hids) != hugepages:
                    self._rollback(order, STATUS_FAILED, "核/大页预留异常，已归还本单全部资源")
                    return self._public_order(order)

                receipt = self.receipts.get(order["receipt_id"]) if order["receipt_id"] else None
                if receipt is not None and receipt["status"] == RECEIPT_HELD:
                    order["status"] = STATUS_WAITING
                    order["status_text"] = STATUS_TEXT[STATUS_WAITING]
                    order["reason"] = (
                        f"已在 {zone_name} 同一区预留 {cores} 个独占核、{hugepages} 个大页"
                        f"及 VF {','.join(receipt['vf_ids'])}；设备插件回执 "
                        f"{order['receipt_id']} 被扣住，其他申请不受阻塞。"
                    )
                    self._event(oid, "order", None, zone_idx, "waiting_receipt",
                                detail=order["reason"])
                else:
                    self._admit(
                        order,
                        f"核/大页已在 {zone_name} 先预留，且回执即时放行；"
                        f"核 {cores} + 大页 {hugepages}"
                        + (f" + VF {vf}" if vf else "")
                        + " 在同一区领齐，Pod 准入。",
                    )
            else:
                # after_receipt：此刻不动核/大页，只登记计划区。
                receipt = self.receipts.get(order["receipt_id"]) if order["receipt_id"] else None
                if receipt is not None and receipt["status"] == RECEIPT_HELD:
                    order["status"] = STATUS_WAITING
                    order["status_text"] = STATUS_TEXT[STATUS_WAITING]
                    order["reason"] = (
                        f"按“回执后分配”策略，核/大页暂不占用；计划在 {zone_name} 同区分配；"
                        f"回执 {order['receipt_id']} 扣住中（VF {','.join(receipt['vf_ids'])} 已由"
                        f"设备插件选定并预留），放行后再分核/大页。"
                    )
                    self._event(oid, "order", None, zone_idx, "waiting_receipt",
                                detail=order["reason"])
                else:
                    # 无 VF 单没有回执；或 VF 回执未扣住已自动放行 → 立即分配。
                    self._allocate_cpu_hp_after_receipt(order)

            return self._public_order(order)

    # ------------------------------------------------------------- 停机回收
    def _vf_records(self, order: dict) -> list[dict]:
        return [r for r in order["resources"] if r["kind"] == KIND_VF]

    def _release_resources(self, order: dict, kinds: set[str], phase: str, cause: str) -> list[str]:
        """归还本单名下指定类别的资源；owner 不是本单的资源一律跳过（防重复归还）。"""
        released = []
        for rec in list(order["resources"]):
            if rec["kind"] not in kinds:
                continue
            rid = rec["id"]
            if self.owners.get(rid) != order["id"]:
                # 理论上不会发生；即便发生（例如 owner 已被新单占用）也绝不清空，
                # 保证「回执重送」不会动到已经分给新单的资源。
                self._event(
                    order["id"], rec["kind"], rid, rec["zone"], "return_skip",
                    detail=f"资源 {rid} 当前 owner 为 {self.owners.get(rid)}，不是本单，跳过归还",
                    released_phase=rec["phase"],
                )
                continue
            self.owners[rid] = None
            order["resources"].remove(rec)
            order["reclaim"]["released"][
                KIND_CORES if rec["kind"] == KIND_CORES else
                KIND_HP if rec["kind"] == KIND_HP else KIND_VF
            ] += 1
            self._event(
                order["id"], rec["kind"], rid, rec["zone"], "return",
                detail=f"停机回收：归还{KIND_LABEL[rec['kind']]} {rid}（{cause}）",
                released_phase=rec["phase"],
            )
            released.append(rid)
        return released

    def _check_reclaim(self, order: dict) -> None:
        """资源全部归还后才置为回收完成（调用方持锁）。"""
        if order["status"] in (STATUS_UNBINDING, STATUS_UNBIND_FAILED) and not order["resources"]:
            order["status"] = STATUS_RECLAIMED
            order["status_text"] = STATUS_TEXT[STATUS_RECLAIMED]
            order["reclaim"]["completed_at"] = _now()
            order["reason"] = (
                "核、大页、VF 均已归还，本单资源回收完成。"
            )
            self._event(order["id"], "order", None, order["zone"], "reclaim_done",
                        detail="本单全部资源已归还，回收完成")

    def confirm_downtime(self, order_id: str, reclaim_style: str = RECLAIM_STYLE_STOP_FIRST) -> dict:
        """压测结束、确认 Pod 已停机后发起回收。

        reclaim_style:
          * stop_first：确认停机即归还核/大页；无 VF 单直接完成回收；
            有 VF 单等待一次解绑回执，成功时再归还 VF。
          * with_unbind：确认停机时核/大页先不归还，等一次解绑回执成功后再一起归还
            （失败则核/大页与 VF 都保持占用）。
        """
        if reclaim_style not in RECLAIM_STYLES:
            raise ValidationError(f"回收方式只能是 {sorted(RECLAIM_STYLES)}，收到：{reclaim_style!r}")
        with self._lock:
            order = self.orders.get(order_id)
            if order is None:
                raise NotFoundError(f"订单不存在：{order_id}")
            if order["status"] not in AVAILABLE_FOR_DOWNTIME:
                raise ConflictError(
                    f"{order_id} 当前状态为「{STATUS_TEXT[order['status']]}」，"
                    "只有已准入（未开始回收）的订单才能确认停机。"
                )
            reclaim = order["reclaim"]
            reclaim["reclaim_style"] = reclaim_style
            reclaim["node_downtime_ack"] = True
            self._event(order["id"], "order", None, order["zone"], "downtime_ack",
                        detail=f"值班员确认 Pod 已停机，回收方式={RECLAIM_STYLES[reclaim_style]}")

            vf_records = self._vf_records(order)
            if not vf_records:
                released = self._release_resources(order, {KIND_CORES, KIND_HP}, "停机确认", "确认停机")
                reclaim["cpu_hp_released_at"] = _now()
                order["status"] = STATUS_UNBINDING
                order["status_text"] = STATUS_TEXT[STATUS_UNBINDING]
                self._event(order["id"], "order", None, order["zone"], "cpu_hp_release",
                            detail=f"无 VF 单：确认停机即归还核/大页 {', '.join(released) or '（无）'}")
                self._check_reclaim(order)
                return self._public_order(order)

            if reclaim_style == RECLAIM_STYLE_STOP_FIRST:
                # 选「停机即还」：核/大页先归还，VF 等解绑回执。
                released = self._release_resources(order, {KIND_CORES, KIND_HP}, "停机确认", "确认停机")
                reclaim["cpu_hp_released_at"] = _now()
                detail = (f"确认停机：核/大页已归还 {', '.join(released) or '（无）'}；"
                          "VF 仍归本单，等待解绑回执")
            else:
                # 选「解绑成功后一起归还」：此刻不动任何资源，等解绑成功。
                detail = "确认停机：选择解绑成功后一起归还，核/大页与 VF 暂不归还，等待解绑回执"

            order["status"] = STATUS_UNBINDING
            order["status_text"] = STATUS_TEXT[STATUS_UNBINDING]
            reclaim["attempts"] = 1
            receipt = self._create_unbind_receipt(order, _now(), None)
            reclaim["vf_release_requested_at"] = receipt["created_at"]
            reclaim["last_attempt"] = {
                "receipt_id": receipt["id"],
                "attempt": 1,
                "started_at": receipt["created_at"],
                "result": None,
            }
            self._event(order["id"], "order", None, order["zone"], "cpu_hp_release"
                        if reclaim_style == RECLAIM_STYLE_STOP_FIRST else "reclaim_wait",
                        detail=f"{detail}；解绑回执 {receipt['id']}")
            order["reason"] = (
                f"已停机（{RECLAIM_STYLES[reclaim_style]}）："
                + ("核/大页已归还；" if reclaim_style == RECLAIM_STYLE_STOP_FIRST
                   else "核/大页与 VF 均未归还；")
                + f"VF {', '.join(r['id'] for r in self._vf_records(order))} 仍归本单，"
                f"等待解绑回执 {receipt['id']}。解绑成功前其他申请照常办理。"
            )
            self._event(order["id"], "order", None, order["zone"], "waiting_unbind",
                        detail=order["reason"])
            return self._public_order(order)

    def _create_unbind_receipt(self, order: dict, ts: str, previous: str | None) -> dict:
        """为一次解绑尝试生成回执（每次尝试一张，只认本次结果）。"""
        self._receipt_seq += 1
        rid = f"R{self._receipt_seq}"
        self.receipts[rid] = {
            "id": rid,
            "order_id": order["id"],
            "vf_ids": [r["id"] for r in self._vf_records(order)],
            "status": RECEIPT_HELD,
            "created_at": ts,
            "resolved_at": None,
            "note": ("解绑回执（设备插件解绑结果），由演练网页人工放行/拒绝"
                     if previous is None
                     else f"解绑重试第 {order['reclaim']['attempts']} 次回执，替代 {previous}"),
            "kind": RECEIPT_KIND_UNBIND,
            "claimed_ids": [],
        }
        order["reclaim"]["receipt_tokens"].append(rid)
        self._event(
            order["id"], "receipt", rid, order["zone"], "receipt_created",
            detail=f"设备插件解绑回执 {rid}（VF {', '.join(self.receipts[rid]['vf_ids']) or '—'}）",
            receipt_kind=RECEIPT_KIND_UNBIND,
        )
        return self.receipts[rid]

    def retry_unbind(self, order_id: str) -> dict:
        """解绑失败后重试：作废上一次解绑回执，生成新回执；之后只认新回执的结果。"""
        with self._lock:
            order = self.orders.get(order_id)
            if order is None:
                raise NotFoundError(f"订单不存在：{order_id}")
            if order["status"] != STATUS_UNBIND_FAILED:
                raise ConflictError(
                    f"{order_id} 当前状态为「{STATUS_TEXT[order['status']]}」，"
                    "只有「解绑失败」的订单才能重试。"
                )
            previous = order["reclaim"]["last_attempt"]["receipt_id"]
            old = self.receipts[previous]
            old["status"] = RECEIPT_STALE
            old["resolved_at"] = _now()
            old["note"] = f"已被 {order_id} 的解绑重试作废，结果不再生效"
            order["reclaim"]["attempts"] += 1
            order["reclaim"]["last_error"] = None
            order["reclaim"]["vf_release_requested_at"] = _now()
            receipt = self._create_unbind_receipt(order, _now(), previous)
            order["reclaim"]["last_attempt"] = {
                "receipt_id": receipt["id"],
                "attempt": order["reclaim"]["attempts"],
                "started_at": receipt["created_at"],
                "result": None,
            }
            order["status"] = STATUS_UNBINDING
            order["status_text"] = STATUS_TEXT[STATUS_UNBINDING]
            order["reason"] = (
                f"解绑重试第 {order['reclaim']['attempts']} 次：新回执 {receipt['id']}，"
                f"上一次回执 {previous} 已作废；VF 仍归本单。"
            )
            self._event(order["id"], "order", None, order["zone"], "unbind_retry",
                        detail=order["reason"], superseded_receipt=previous)
            return self._public_order(order)

    def _handle_unbind_result(self, order: dict, receipt: dict, approved: bool) -> dict:
        """只处理当前生效的解绑回执；过期回执已被置为 stale，不会走到这里。"""
        reclaim = order["reclaim"]
        if approved:
            ts = _now()
            reclaim["last_attempt"]["result"] = "approved"
            reclaim["unbound_by_receipt"] = receipt["id"]
            released = self._release_resources(order, {KIND_VF}, receipt["id"], "解绑成功")
            self._event(order["id"], "order", None, order["zone"], "vf_release",
                        detail=f"回执 {receipt['id']} 解绑成功：归还 VF {', '.join(released) or '（无）'}")
            if reclaim["cpu_hp_released_at"] is None:
                # 「解绑成功后一起归还」：此时才归还核/大页。
                more = self._release_resources(order, {KIND_CORES, KIND_HP}, receipt["id"], "解绑成功后一并归还")
                reclaim["cpu_hp_released_at"] = ts
                if more:
                    self._event(order["id"], "order", None, order["zone"], "cpu_hp_release",
                                detail=f"解绑成功后一并归还核/大页 {', '.join(more)}")
            reclaim["vf_released_at"] = ts
            order["reason"] = (
                f"解绑回执 {receipt['id']} 成功，VF 已归还；"
                + ("本单全部资源已归还。" if not order["resources"] else "仍有资源未归还。")
            )
            self._check_reclaim(order)
            if order["status"] != STATUS_RECLAIMED:
                order["status_text"] = STATUS_TEXT[order["status"]]
        else:
            reclaim["vf_released_at"] = None
            reclaim["last_attempt"]["result"] = "rejected"
            reclaim["last_error"] = f"设备插件解绑回执 {receipt['id']} 失败"
            order["status"] = STATUS_UNBIND_FAILED
            order["status_text"] = STATUS_TEXT[STATUS_UNBIND_FAILED]
            order["reason"] = (
                f"设备插件解绑回执 {receipt['id']} 失败：VF "
                f"{', '.join(r['id'] for r in self._vf_records(order))} 仍归本单，"
                "核/大页保持已归还；可重试解绑（重试后只认新回执）。"
            )
            self._event(order["id"], "order", None, order["zone"], "unbind_failed",
                        detail=order["reason"], receipt_id=receipt["id"])
        return self._public_order(order)

    def _resolve_unbind_receipt(self, receipt: dict, action: str) -> tuple[dict, dict]:
        """解绑回执处理：只认当前生效回执，作废/重复/迟到的结果一律不生效。"""
        order = self.orders[receipt["order_id"]]
        reclaim = order["reclaim"]
        current = reclaim["last_attempt"]["receipt_id"] if reclaim["last_attempt"] else None

        if receipt["status"] == RECEIPT_STALE:
            reclaim["stray_receipts_ignored"] += 1
            self._event(order["id"], "receipt", receipt["id"], order["zone"], "receipt_stale",
                        detail=f"过期回执 {receipt['id']}（已被重试作废）结果被忽略，未改动任何资源",
                        receipt_kind=RECEIPT_KIND_UNBIND)
            raise ConflictError(
                f"回执 {receipt['id']} 已被解绑重试作废，结果不再生效；"
                f"请以本次回执 {current} 为准。"
            )
        if receipt["status"] != RECEIPT_HELD or receipt["id"] != current:
            raise ConflictError(
                f"回执 {receipt['id']} 当前状态为「{RECEIPT_TEXT[receipt['status']]}」"
                f"（当前生效解绑回执 {current}），不能重复操作；每张回执只处理一次。"
            )
        if order["status"] not in (STATUS_UNBINDING, STATUS_UNBIND_FAILED):
            raise ConflictError(
                f"订单 {order['id']} 当前状态为「{STATUS_TEXT[order['status']]}」，"
                "不需要解绑。"
            )

        approved = action == "release"
        receipt["status"] = RECEIPT_APPROVED if approved else RECEIPT_REJECTED
        receipt["resolved_at"] = _now()
        receipt["note"] = "演练操作：解绑成功" if approved else "演练操作：解绑失败"
        order_view = self._handle_unbind_result(order, receipt, approved)
        return order_view, self._public_receipt(receipt)

    # ------------------------------------------------------------- 全局回执处理
    def resolve_receipt(self, receipt_id: str, action: str) -> tuple[dict, dict]:
        """处理一张回执：分配回执（release/reject）或解绑回执（release=解绑成功 / reject=失败）。

        每张回执只能处理一次；重复操作 409；未知回执 404。已被重试作废的解绑回执
        再被送达时按「过期回执」忽略并返回 409，不会重复归还资源。
        """
        if action not in ("release", "reject"):
            raise ValidationError(f"回执动作只能是 release/reject，收到：{action!r}")
        with self._lock:
            receipt = self.receipts.get(receipt_id)
            if receipt is not None and receipt["kind"] == RECEIPT_KIND_UNBIND:
                return self._resolve_unbind_receipt(receipt, action)
            if receipt is None:
                raise NotFoundError(f"回执不存在：{receipt_id}")
            if receipt["status"] != RECEIPT_HELD:
                raise ConflictError(
                    f"回执 {receipt_id} 当前状态为「{RECEIPT_TEXT[receipt['status']]}」，"
                    f"不能重复操作；每张扣住的回执只能放行或拒绝一次。"
                )
            order = self.orders[receipt["order_id"]]
            if order["status"] != STATUS_WAITING:
                raise ConflictError(
                    f"回执 {receipt_id} 所属订单 {order['id']} 状态为"
                    f"「{STATUS_TEXT[order['status']]}」，分配回执已不再生效。"
                )
            zone_name = self.zones[order["zone"]]["name"] if order["zone"] is not None else "?"

            if action == "release":
                receipt["status"] = RECEIPT_APPROVED
                receipt["resolved_at"] = _now()
                receipt["note"] = "演练操作：放行回执，设备插件分配生效"
                self._event(order["id"], "receipt", receipt_id, order["zone"],
                            "receipt_release", detail=f"回执 {receipt_id} 被放行")
                if order["policy"] == POLICY_RESERVE_FIRST:
                    self._admit(
                        order,
                        f"回执 {receipt_id} 已放行；{zone_name} 内本单预留的核/大页/VF "
                        f"全部转为正式分配，同区资源领齐，Pod 准入。",
                    )
                else:
                    # 放行时才真正分配核/大页；若期间该区被其他单占满则失败回滚（含 VF）。
                    self._allocate_cpu_hp_after_receipt(order)
            else:
                receipt["status"] = RECEIPT_REJECTED
                receipt["resolved_at"] = _now()
                receipt["note"] = "演练操作：拒绝回执，设备插件分配作废"
                self._event(order["id"], "receipt", receipt_id, order["zone"],
                            "receipt_reject", detail=f"回执 {receipt_id} 被拒绝")
                self._rollback(
                    order, STATUS_RECEIPT_REJECTED,
                    f"设备插件回执 {receipt_id} 被拒绝，本单分配作废；"
                    f"已领取/预留的核、大页、VF 已全部归还各区余量。",
                )
            return self._public_order(order), self._public_receipt(receipt)

    # ------------------------------------------------------------- 全量快照
    def snapshot(self) -> dict:
        with self._lock:
            zones_view = []
            for zone in self.zones:
                zones_view.append({
                    "index": zone["index"],
                    "name": zone["name"],
                    "totals": {
                        KIND_CORES: zone["cores_total"],
                        KIND_HP: zone["hp_total"],
                        KIND_VF: zone["vf_total"],
                    },
                    "free": self._free_counts(zone),
                    "resources": {
                        KIND_CORES: [
                            {"id": rid, "owner": self.owners[rid]} for rid in zone["core_ids"]
                        ],
                        KIND_HP: [
                            {"id": rid, "owner": self.owners[rid]} for rid in zone["hp_ids"]
                        ],
                        KIND_VF: [
                            {"id": rid, "owner": self.owners[rid]} for rid in zone["vf_ids"]
                        ],
                    },
                })
            return {
                "service": "numa-admission-drill",
                "server_time": _now(),
                "reset_count": self.reset_count,
                "config": copy.deepcopy(self.config),
                "zones": zones_view,
                "orders": [self._public_order(o) for o in self.orders.values()],
                "receipts": [self._public_receipt(r) for r in self.receipts.values()],
                "ledger": list(self.ledger),
                "vf_ledger": [e for e in self.ledger if e["kind"] == KIND_VF],
            }
