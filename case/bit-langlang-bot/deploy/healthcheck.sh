#!/usr/bin/env bash
# 健康检查：服务是否存活 + 最近日志是否有异常
# 可配合 cron 每 5 分钟跑一次；systemd 本身已带 Restart=always
set -euo pipefail
SERVICE="bit-langlang-bot"

if ! systemctl is-active --quiet "$SERVICE"; then
    echo "[FAIL] $SERVICE 未运行"
    systemctl status "$SERVICE" --no-pager | tail -10
    exit 1
fi
echo "[OK] $SERVICE 运行中"

echo "--- 最近 20 行日志 ---"
journalctl -u "$SERVICE" -n 20 --no-pager
