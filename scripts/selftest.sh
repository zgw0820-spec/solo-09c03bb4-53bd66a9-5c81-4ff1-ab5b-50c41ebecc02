#!/usr/bin/env bash
# 自测脚本：
# - 有 Docker Compose：构建启动栈 → 容器内跑 pytest（FakeStore 单元 + 对真实
#   MinIO/API 的 live 集成）→ 宿主跑 scripts/demo.py 全流程断言。
# - 无 Docker：使用仓库 .venv（若存在）或系统 python 跑离线 pytest（FakeStore）。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  DC="docker compose"
  echo "[selftest] 检测到 Docker Compose v2，启动完整栈 …"
  $DC up -d --build

  echo "[selftest] 等待 API 健康 …"
  for i in $(seq 1 90); do
    if curl -fsS http://localhost:8000/healthz >/dev/null 2>&1; then break; fi
    sleep 2
    [ "$i" -eq 90 ] && { echo "API 等待超时" >&2; $DC logs --tail 100 api; exit 1; }
  done

  echo "[selftest] 等待种子完成 …"
  for i in $(seq 1 60); do
    [ -f demo/seed-state.json ] && break
    sleep 2
  done

  echo "[selftest] 运行 pytest（容器内，含对 http://api:8000 的 live 用例）…"
  $DC run --rm -e BASE_URL=http://api:8000 api python -m pytest -q tests

  echo "[selftest] 运行端到端演示断言 …"
  python3 scripts/demo.py all
  echo "[selftest] 全部通过。"
elif command -v docker-compose >/dev/null 2>&1; then
  DC="docker-compose"
  echo "[selftest] 检测到 docker-compose v1，启动完整栈 …"
  $DC up -d --build
  for i in $(seq 1 90); do
    if curl -fsS http://localhost:8000/healthz >/dev/null 2>&1; then break; fi
    sleep 2
    [ "$i" -eq 90 ] && { echo "API 等待超时" >&2; $DC logs --tail 100 api; exit 1; }
  done
  for i in $(seq 1 60); do [ -f demo/seed-state.json ] && break; sleep 2; done
  $DC run --rm -e BASE_URL=http://api:8000 api python -m pytest -q tests
  python3 scripts/demo.py all
else
  echo "[selftest] 未检测到 Docker Compose，运行离线测试（FastAPI TestClient + 内存版归档）…"
  if [ -x .venv/bin/python ]; then
    PY=.venv/bin/python
  elif command -v python3 >/dev/null 2>&1; then
    PY=python3
  else
    echo "需要 python3" >&2; exit 1
  fi
  "$PY" -m pytest -q tests
  echo "[selftest] 离线测试通过。如需对真实 MinIO 自测，见 README「本地无 Docker 自测」。"
fi
