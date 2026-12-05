#!/usr/bin/env bash
# 本地一键交付核对：单元/HTTP 测试 → 启动 Flask 演练台 → 运行端到端演练脚本 → 关闭服务。
# 用法：bash scripts/verify.sh [port]   （默认 8000）
set -euo pipefail

PORT="${1:-${PORT:-8000}}"
BASE="http://127.0.0.1:${PORT}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "== 1/3 单元 / HTTP 测试 =="
python3 -m unittest discover -s tests

echo "== 2/3 启动演练台：python3 -m app.server（端口 ${PORT}） =="
PYTHONPATH="$ROOT" HOST=127.0.0.1 PORT="$PORT" python3 -m app.server \
  > /tmp/numa-verify-server.log 2>&1 &
SRV_PID=$!
cleanup() {
  kill "${SRV_PID}" 2>/dev/null || true
  wait "${SRV_PID}" 2>/dev/null || true
}
trap cleanup EXIT

ready=0
for _ in $(seq 1 50); do
  if curl -fsS "${BASE}/api/health" >/dev/null 2>&1; then ready=1; break; fi
  sleep 0.2
done
if [ "${ready}" -ne 1 ]; then
  echo "服务未能在 10s 内就绪，日志末尾：" >&2
  tail -30 /tmp/numa-verify-server.log >&2 || true
  exit 1
fi
echo "健康检查通过：${BASE}/api/health"

echo "== 3/3 端到端剧本核对 =="
python3 scripts/drill.py --base-url "${BASE}" --json scripts/drill-report.json

echo "== 全部核对完成 =="
