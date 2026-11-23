#!/usr/bin/env bash
# ============================================================
# 安装「每天凌晨自动从 GitHub 拉代码」的 systemd timer
#
# 用法（在 bot 目录里）：
#   sudo bash deploy/install_autoupdate.sh                 # 默认每天 03:00
#   sudo bash deploy/install_autoupdate.sh --time 04:30    # 自定义时间
#   sudo bash deploy/install_autoupdate.sh --uninstall     # 卸载
#
# 前置条件：目录已经是 git 仓库且配好了 remote（见手册第 10 节）
# ============================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(stat -c '%U' "$APP_DIR")}"
AT_TIME="03:00"
UNINSTALL=0

while [ $# -gt 0 ]; do
    case "$1" in
        --time) AT_TIME="${2:-03:00}"; shift 2 ;;
        --uninstall) UNINSTALL=1; shift ;;
        *) echo "未知参数: $1"; exit 1 ;;
    esac
done

read_yaml() {
    grep -E "^$1:" "$APP_DIR/config.yaml" 2>/dev/null | head -1 \
        | sed -E 's/^[^:]*:[[:space:]]*//' | tr -d '"'\''' || true
}
SERVICE="$(read_yaml service_name)"; [ -n "$SERVICE" ] || SERVICE="tradebot"
UNIT="${SERVICE}-autoupdate"

if [ "$EUID" -ne 0 ]; then
    echo "[错误] 需要 root：sudo bash deploy/install_autoupdate.sh"
    exit 1
fi

# ---------- 卸载 ----------
if [ "$UNINSTALL" = "1" ]; then
    systemctl disable --now "${UNIT}.timer" >/dev/null 2>&1 || true
    rm -f "/etc/systemd/system/${UNIT}.timer" "/etc/systemd/system/${UNIT}.service"
    systemctl daemon-reload
    echo "已卸载 ${UNIT}.timer"
    exit 0
fi

# ---------- 前置检查 ----------
if [ ! -d "$APP_DIR/.git" ]; then
    echo "[错误] $APP_DIR 不是 git 仓库。先做："
    echo "  cd $APP_DIR"
    echo "  git init && git add -A && git commit -m 'init'"
    echo "  git remote add origin git@github.com:你的账号/仓库.git"
    echo "  git branch -M main && git push -u origin main"
    exit 1
fi

REMOTE="$(sudo -u "$RUN_USER" git -c safe.directory="$APP_DIR" -C "$APP_DIR" remote get-url origin 2>/dev/null || true)"
if [ -z "$REMOTE" ]; then
    echo "[错误] 没配 git remote。执行："
    echo "  cd $APP_DIR"
    echo "  git remote add origin git@github.com:你的账号/仓库.git"
    exit 1
fi

# 校验时间格式
if ! [[ "$AT_TIME" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]]; then
    echo "[错误] 时间格式应为 HH:MM，例如 03:00"
    exit 1
fi
HH="${AT_TIME%%:*}"
MM="${AT_TIME##*:}"

chmod +x "$APP_DIR/deploy/auto_update.sh"

echo "==> 生成 ${UNIT}.service / .timer"
echo "    目录   : $APP_DIR"
echo "    服务   : $SERVICE"
echo "    运行用户: $RUN_USER"
echo "    remote : $REMOTE"
echo "    执行时间: 每天 $AT_TIME"

cat > "/etc/systemd/system/${UNIT}.service" <<EOF
[Unit]
Description=Auto update for ${SERVICE} (git pull + restart)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=root
WorkingDirectory=$APP_DIR
ExecStart=/bin/bash $APP_DIR/deploy/auto_update.sh
TimeoutStartSec=300
Nice=10
IOSchedulingClass=idle
EOF

cat > "/etc/systemd/system/${UNIT}.timer" <<EOF
[Unit]
Description=Daily auto update for ${SERVICE}

[Timer]
OnCalendar=*-*-* ${HH}:${MM}:00
# 加 10 分钟随机延迟：两个频道不会同一秒重启、也不会和别的任务撞
RandomizedDelaySec=600
Persistent=true
Unit=${UNIT}.service

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now "${UNIT}.timer" >/dev/null

echo
echo "=================================================="
echo "  已安装"
echo "=================================================="
echo "  查看下次执行: systemctl list-timers ${UNIT}.timer"
echo "  手动跑一次  : sudo systemctl start ${UNIT}.service"
echo "  看日志      : tail -f $APP_DIR/logs/autoupdate.log"
echo "  卸载        : sudo bash deploy/install_autoupdate.sh --uninstall"
echo "=================================================="
