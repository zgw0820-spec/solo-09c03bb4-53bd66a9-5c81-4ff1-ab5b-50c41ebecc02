#!/usr/bin/env bash
# 演示入口：默认跑完整交错流程（种子冲突 + 可重复冲突循环 + 恢复成功）。
# 用法：./scripts/demo.sh [all|conflict|recover|status]
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export BASE_URL="${BASE_URL:-http://localhost:8000}"
exec python3 scripts/demo.py "${@:-all}"
