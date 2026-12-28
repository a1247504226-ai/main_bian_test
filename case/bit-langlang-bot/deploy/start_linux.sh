#!/usr/bin/env bash
# Linux 交互启动菜单（手动前台运行；常驻请用 systemd）
# 用法：bash deploy/start_linux.sh
set -euo pipefail
cd "$(dirname "$0")/.."

PY=".venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="python3"
    echo "[warn] 未找到 .venv，使用系统 python3（请先 pip install -r requirements.txt）"
fi

echo "================================================="
echo "   Bit Langlang Auto Trader"
echo "================================================="
echo ""
echo "  [1] 测试网 + 只打印        (最安全，默认)"
echo "  [2] 测试网 + 真实下单      (虚拟资金，需测试网 API key)"
echo "  [3] 检查配置 / 连通性"
echo "  [4] 9 年 BTC 回测"
echo "  [5] 主网 + 真实下单        (真实资金，谨慎)"
echo ""
read -r -p "选择 [1]: " choice
choice="${choice:-1}"

case "$choice" in
    1) echo "=== 测试网 + 只打印 ==="; TESTNET=1 DRY_RUN=1 "$PY" bot.py ;;
    2) echo "=== 测试网 + 真实下单 ==="; TESTNET=1 DRY_RUN=0 ALLOW_LIVE=1 "$PY" bot.py ;;
    3) echo "=== 自检 ==="; "$PY" bot.py --check ;;
    4) echo "=== 9 年回测（最终配置）==="; \
       HTF=1440 TRAIL_MODE=from_peak TRAIL_PCT=0.15 DYN_LEV=1 VOL_MULT=2.5 \
       "$PY" backtest_long.py --data data/BTCUSDT_1m.npz --compound --parts 3 --out data/bt_final.csv ;;
    5) echo "=== 主网 + 真实下单 (REAL MONEY) ==="; \
       read -r -p "确认使用主网真实资金？输入 YES 继续: " confirm; \
       if [ "$confirm" != "YES" ]; then echo "已取消"; exit 0; fi; \
       TESTNET=0 DRY_RUN=0 ALLOW_LIVE=1 "$PY" bot.py --live ;;
    *) echo "无效选择"; exit 1 ;;
esac
