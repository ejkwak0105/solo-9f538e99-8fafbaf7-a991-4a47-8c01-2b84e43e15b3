"""NUMA 准入演练台 Flask 应用。

路由：
  GET  /                        演练网页
  GET  /api/health              健康检查（Docker healthcheck 用）
  GET  /api/state               全量状态：两区余量/资源 owner、订单、回执、台账
  POST /api/reset               重置为样例节点；可带 {"zones": [...]} 自定义两区配置
  POST /api/orders              提交 Pod 申请 {cores, hugepages, vf, policy, hold_receipt}
  POST /api/receipts/<rid>/release   回执处理：分配回执=放行；解绑回执=解绑成功
  POST /api/receipts/<rid>/reject    回执处理：分配回执=拒绝；解绑回执=解绑失败
  POST /api/orders/<oid>/downtime    压测结束、确认 Pod 已停机 → 发起资源回收
  POST /api/orders/<oid>/unbind-retry 解绑失败后重试（作废旧回执、发新回执）

状态保存在单个引擎实例的内存中，因此容器必须只跑 1 个 gunicorn worker
（compose/Dockerfile 已固定 -w 1，多线程处理并发请求）。
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from .numa_engine import (
    ConflictError,
    NotFoundError,
    NumaDrillEngine,
    ValidationError,
)

app = Flask(__name__)
engine = NumaDrillEngine()


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/health")
def health():
    return jsonify(ok=True, service="numa-admission-drill")


@app.get("/api/state")
def get_state():
    return jsonify(engine.snapshot())


@app.post("/api/reset")
def reset_node():
    data = request.get_json(silent=True)
    config = None
    if isinstance(data, dict):
        config = data.get("zones")
    elif isinstance(data, list):
        config = data
    try:
        engine.reset(config)
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, state=engine.snapshot())


@app.post("/api/orders")
def create_order():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="请求体必须是 JSON 对象"), 400
    try:
        order = engine.submit_order(
            cores=data.get("cores", 0),
            hugepages=data.get("hugepages", 0),
            vf=1 if data.get("vf") else 0,
            policy=data.get("policy", "reserve_first"),
            hold_receipt=bool(data.get("hold_receipt", False)),
        )
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, order=order), 201


@app.post("/api/receipts/<receipt_id>/release")
def release_receipt(receipt_id: str):
    return _resolve(receipt_id, "release")


@app.post("/api/receipts/<receipt_id>/reject")
def reject_receipt(receipt_id: str):
    return _resolve(receipt_id, "reject")


def _resolve(receipt_id: str, action: str):
    try:
        order, receipt = engine.resolve_receipt(receipt_id, action)
    except NotFoundError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    except ConflictError as exc:
        return jsonify(ok=False, error=str(exc)), 409
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, order=order, receipt=receipt, state=engine.snapshot())


@app.post("/api/orders/<order_id>/downtime")
def confirm_downtime(order_id: str):
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    style = data.get("reclaim_style", "stop_first")
    try:
        order = engine.confirm_downtime(order_id, reclaim_style=style)
    except NotFoundError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    except ConflictError as exc:
        return jsonify(ok=False, error=str(exc)), 409
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, order=order, state=engine.snapshot())


@app.post("/api/orders/<order_id>/unbind-retry")
def retry_unbind(order_id: str):
    try:
        order = engine.retry_unbind(order_id)
    except NotFoundError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    except ConflictError as exc:
        return jsonify(ok=False, error=str(exc)), 409
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, order=order, state=engine.snapshot())


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    # threaded=True：扣回执只是内存状态，请求线程不会被挂起，其他申请照常处理。
    app.run(host=host, port=port, threaded=True, debug=False)
