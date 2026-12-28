#!/usr/bin/env bash
# 前台运行（读 .env，适合手动调试）
# 用法：bash deploy/run.sh [--once|--check|--live]
set -euo pipefail
cd "$(dirname "$0")/.."
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"
exec "$PY" -u bot.py "$@"
