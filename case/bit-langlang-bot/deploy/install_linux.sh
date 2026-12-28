#!/usr/bin/env bash
# Linux 一键安装（systemd 常驻 + 自动重启）
# 用法：sudo bash deploy/install_linux.sh
set -euo pipefail

INSTALL_DIR="/opt/bit-langlang-bot"
SERVICE_NAME="bit-langlang-bot"
RUN_USER="${SUDO_USER:-$(whoami)}"

if [ "$(id -u)" -ne 0 ]; then
    echo "[ERROR] 请用 sudo 运行：sudo bash deploy/install_linux.sh"
    exit 1
fi

echo "=== Bit Langlang Bot Linux 安装 ==="
echo "安装目录: $INSTALL_DIR"
echo "运行用户: $RUN_USER"

apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip curl

mkdir -p "$INSTALL_DIR"
cp -r ./*.py "$INSTALL_DIR/"
cp requirements.txt "$INSTALL_DIR/"
cp .env.example "$INSTALL_DIR/.env.example"
cp -r deploy "$INSTALL_DIR/"
if [ ! -f "$INSTALL_DIR/.env" ]; then
    cp .env "$INSTALL_DIR/.env"
fi
mkdir -p "$INSTALL_DIR/logs" "$INSTALL_DIR/data"

cd "$INSTALL_DIR"
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

chown -R "$RUN_USER:$RUN_USER" "$INSTALL_DIR"

# 替换 service 里的用户名
sed "s/^User=ubuntu/User=$RUN_USER/; s/^Group=ubuntu/Group=$RUN_USER/" \
    deploy/bit-langlang-bot.service > /etc/systemd/system/${SERVICE_NAME}.service

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service"
systemctl restart "${SERVICE_NAME}.service"

echo ""
echo "=== 安装完成 ==="
echo "1) 编辑密钥：nano $INSTALL_DIR/.env  (填 EXCHANGE_API_KEY / EXCHANGE_API_SECRET)"
echo "2) 测试网真实下单：把 TESTNET=1 保持，DRY_RUN=0、ALLOW_LIVE=1，然后 systemctl restart $SERVICE_NAME"
echo "3) 查看日志：journalctl -u $SERVICE_NAME -f  或  tail -f $INSTALL_DIR/logs/bot.log"
echo "4) 服务状态：systemctl status $SERVICE_NAME"
echo ""
echo "注意：启动前请确认 .env 里 DRY_RUN=1（只打印）或已配置正确的测试网密钥。"
