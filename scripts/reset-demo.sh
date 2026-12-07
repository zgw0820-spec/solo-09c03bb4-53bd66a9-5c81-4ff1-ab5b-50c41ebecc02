#!/usr/bin/env bash
# 重置演示环境：重建并启动 Compose 栈（清空 MinIO 与 SQLite 卷），重新播种。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if ! command -v docker >/dev/null 2>&1; then
  echo "未找到 docker；本机直跑请参考 README 的“本地无 Docker 自测”一节。" >&2
  exit 1
fi
if docker compose version >/dev/null 2>&1; then
  DC="docker compose"
else
  DC="docker-compose"
fi

echo "[reset] 停止并删除旧栈与数据卷 …"
$DC down -v --remove-orphans || true

echo "[reset] 构建并启动 …"
$DC up -d --build

echo "[reset] 等待 API 健康 …"
for i in $(seq 1 90); do
  if curl -fsS http://localhost:8000/healthz >/dev/null 2>&1; then
    echo "[reset] API 已健康"
    break
  fi
  sleep 2
  [ "$i" -eq 90 ] && { echo "API 等待超时" >&2; $DC logs --tail 80 api; exit 1; }
done

echo "[reset] 等待种子服务写出 demo/seed-state.json …"
for i in $(seq 1 60); do
  if [ -f demo/seed-state.json ]; then
    echo "[reset] 种子状态已生成："
    cat demo/seed-state.json
    exit 0
  fi
  sleep 2
  [ "$i" -eq 60 ] && { echo "播种超时，最近日志：" >&2; $DC logs --tail 80 seed; exit 1; }
done
