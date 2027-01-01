#!/usr/bin/env bash
# ============================================================
# 纯净 Linux 环境一键部署（Ubuntu 20.04/22.04/24.04 或 Debian 11/12）
#
# 用法（在解压后的 bot 目录里）：
#   sudo bash deploy/setup_full.sh
#
# 做这些事：
#   1. 装 Python 3.9+（3.8 系统自动加 deadsnakes PPA）/ venv / chrony / logrotate
#   2. 校准时区 + 时间同步（签名偏差 >5s 会 -1021）
#   3. 建 venv、装 requirements.txt
#   4. 从模板生成 .env.bot（只生成一次，不覆盖已有）
#   5. 装 systemd 服务 + 日志轮转
#   6. 装可选定时任务（每天健康检查 + 每周日 20:00 周报）
#   7. 防火墙只放行 SSH 和本频道的健康端口
#
# 幂等：可重复运行，不会覆盖 .env.bot / session / 账本。
# ============================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"

# 2026-12-14：config.yaml 不入 git，clone 的新机器只有 example 模板
if [ ! -f "$APP_DIR/config.yaml" ] && [ -f "$APP_DIR/config.example.yaml" ]; then
    cp "$APP_DIR/config.example.yaml" "$APP_DIR/config.yaml"
    chown "$RUN_USER" "$APP_DIR/config.yaml" 2>/dev/null || true
    echo "[提示] config.yaml 不存在，已从 config.example.yaml 生成（默认测试网）"
fi

# 2026-12-31：模板与正式配置曾脱节 14 天（example 停在 12-14、正式到 12-28），
# 新机器静默跑到旧口径（连亏3 / 巡检3小时 / 移损0.3% / 缺 5 个风控键靠
# dataclass 默认值接管）。这里做必填键防呆：缺任一键直接中止，不静默回退。
REQUIRED_CONFIG_KEYS="max_sl_pct max_slip_pct max_funding_rate_pct auto_be_pct \
auto_be_check_sec profit_trail_min_pct pos_check_interval max_consecutive_losses \
skip_limit_orders limit_order_ttl_sec"
_missing=""
for _k in $REQUIRED_CONFIG_KEYS; do
    grep -Eq "^${_k}:" "$APP_DIR/config.yaml" || _missing="$_missing $_k"
done
if [ -n "$_missing" ]; then
    echo "[错误] config.yaml 缺少必填项:$_missing"
    echo "       请从最新的 config.example.yaml 同步后再部署，避免静默回退旧口径。"
    exit 1
fi

# ---------- 从 config.yaml 读本频道参数（避免两个频道搞混） ----------
read_yaml() {
    grep -E "^$1:" "$APP_DIR/config.yaml" 2>/dev/null | head -1 | sed -E 's/^[^:]*:[[:space:]]*//' | tr -d '"'\''' || true
}
SERVICE="$(read_yaml service_name)"
[ -n "$SERVICE" ] || SERVICE="tradebot"
HEALTH_PORT="$(read_yaml health_port)"
[ -n "$HEALTH_PORT" ] || HEALTH_PORT="8080"
SESSION_NAME="$(grep -E '^TG_SESSION=' "$APP_DIR/.env.bot" 2>/dev/null | head -1 | cut -d= -f2 || true)"
[ -n "$SESSION_NAME" ] || SESSION_NAME="telegram_monitor"

echo "=================================================="
echo "  Binance TG Trader - Full Setup (Linux)"
echo "=================================================="
echo "  项目目录 : $APP_DIR"
echo "  运行用户 : $RUN_USER"
echo "  服务名   : $SERVICE"
echo "  健康端口 : $HEALTH_PORT"
echo "  TG session: $SESSION_NAME"
echo

if [ "$EUID" -ne 0 ]; then
    echo "[错误] 需要 root：sudo bash deploy/setup_full.sh"
    exit 1
fi

# 非 ASCII 路径（中文目录）systemd 可用，但建议挪到纯英文路径
if printf '%s' "$APP_DIR" | LC_ALL=C grep -q '[^ -~]'; then
    echo "[提示] 当前路径含中文，systemd 一般可用，但建议部署到纯英文路径："
    echo "       例如 /home/$RUN_USER/bot_ch1 和 /home/$RUN_USER/bot_ch2"
    echo "       cp -r \"$APP_DIR\" /home/$RUN_USER/bot && cd /home/$RUN_USER/bot"
    echo "       （本脚本继续执行，若后续 systemd 报路径错，请按上面迁移）"
fi

# ---------- 1. 系统依赖 ----------
echo "==> [1/7] 系统依赖"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq || { echo "[错误] apt-get update 失败，检查网络/换源"; exit 1; }
apt-get install -y -qq \
    python3 python3-venv python3-pip python3-dev build-essential \
    curl wget git unzip chrony logrotate ca-certificates cron \
    || { echo "[错误] 系统依赖安装失败"; exit 1; }

# ---------- 2. Python 版本（3.8 自动装 3.9） ----------
PY_OK=$(python3 -c 'import sys; print(1 if sys.version_info >= (3,9) else 0)')
if [ "$PY_OK" != "1" ]; then
    echo "==> [2/7] 当前 Python $(python3 -V 2>&1)，低于 3.9，尝试装 3.10"
    if grep -q '^ID=ubuntu' /etc/os-release && \
       grep -Eq 'VERSION_ID="(20.04|22.04)"' /etc/os-release; then
        apt-get install -y -qq software-properties-common
        add-apt-repository -y ppa:deadsnakes/ppa >/dev/null 2>&1 || true
        apt-get update -qq
        apt-get install -y -qq python3.10 python3.10-venv python3.10-dev
        ln -sf "$(command -v python3.10)" /usr/local/bin/python3
    else
        apt-get install -y -qq python3.9 python3.9-venv python3.9-dev 2>/dev/null || true
        PY=$(command -v python3.9 || true)
        [ -n "$PY" ] && ln -sf "$PY" /usr/local/bin/python3
    fi
fi
PY_VER=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
echo "==> [2/7] Python 版本: $PY_VER"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)' \
    || { echo "[错误] 无法获得 Python 3.9+，请手动安装"; exit 1; }

# ---------- 3. 时间同步 ----------
echo "==> [3/7] 时区 + 时间同步（签名偏差 >5s 会 -1021）"
timedatectl set-timezone Asia/Shanghai >/dev/null 2>&1 || true
 systemctl enable --now chrony >/dev/null 2>&1 || true
systemctl enable --now cron >/dev/null 2>&1 || true

# ---------- 4. venv + 依赖 ----------
echo "==> [4/7] venv + Python 依赖"
if [ ! -x "$APP_DIR/venv/bin/python" ]; then
    sudo -u "$RUN_USER" python3 -m venv "$APP_DIR/venv" \
        || { echo "[错误] venv 创建失败"; exit 1; }
fi
sudo -u "$RUN_USER" "$APP_DIR/venv/bin/pip" install -q --upgrade pip setuptools wheel
sudo -u "$RUN_USER" "$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt" \
    || { echo "[错误] Python 依赖安装失败"; exit 1; }
mkdir -p "$APP_DIR/state" "$APP_DIR/logs"
chown -R "$RUN_USER:$RUN_USER" "$APP_DIR"

# ---------- 5. .env.bot ----------
if [ ! -f "$APP_DIR/.env.bot" ]; then
    echo "==> [5/7] 从模板生成 .env.bot"
    cp "$APP_DIR/.env.bot.example" "$APP_DIR/.env.bot"
    chown "$RUN_USER:$RUN_USER" "$APP_DIR/.env.bot"
    echo
    echo "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
    echo "  请先填写 .env.bot 再重新运行本脚本："
    echo "     vi $APP_DIR/.env.bot"
    echo "  必填：BINANCE_MAINNET_API_KEY / BINANCE_MAINNET_API_SECRET"
    echo "        TG_API_ID / TG_API_HASH / TG_PHONE / TG_CHANNEL / TG_SESSION"
    echo "  注意：TG_SESSION 必须与本频道一致（当前 $SESSION_NAME）"
    echo "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
    exit 0
fi
chmod 600 "$APP_DIR/.env.bot"
echo "==> [5/7] .env.bot 已存在（未改动）"

if [ ! -f "$APP_DIR/${SESSION_NAME}.session" ]; then
    echo "[提示] 没找到 ${SESSION_NAME}.session"
    echo "       把 Windows 上对应频道的 .session 传到 $APP_DIR/"
    echo "       或按手册第 6 节首次手动登录生成"
fi

# ---------- 6. systemd ----------
echo "==> [6/7] systemd 服务 + 日志轮转"
cat > "/etc/systemd/system/${SERVICE}.service" <<EOF
[Unit]
Description=Binance TG Auto Trader ($SERVICE)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
Group=$RUN_USER
WorkingDirectory=$APP_DIR
Environment="PYTHONUNBUFFERED=1"
ExecStart=$APP_DIR/venv/bin/python trader.py
Restart=always
RestartSec=10
StartLimitBurst=50
StartLimitIntervalSec=600
NoNewPrivileges=true
PrivateTmp=true
StandardOutput=journal
StandardError=journal
SyslogIdentifier=$SERVICE

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null 2>&1 || true

# 2026-12-07：不装 logrotate，日志轮转由程序 TimedRotatingFileHandler
# 内置（每天、保留14天）。两套同时轮转同一文件会互相踩（copytruncate
# 截断瞬间 TimedRotatingFileHandler 正在改名 → 日志丢失/被截断）。
echo "==> 日志轮转由程序内置，跳过 logrotate"

# ---------- 7. 防火墙 + 定时任务 ----------
echo "==> [7/7] 防火墙 + 定时任务"
if command -v ufw >/dev/null 2>&1; then
    ufw allow 22/tcp >/dev/null 2>&1 || true
    ufw allow "${HEALTH_PORT}/tcp" >/dev/null 2>&1 || true
fi

# 每天 09:00 健康检查：进程挂了自动拉起并记日志（systemd 已 Restart，这里是双保险）
CRON_TAG="# ${SERVICE}-healthcheck"
CRON_LINE="0 9 * * * systemctl is-active --quiet ${SERVICE} || systemctl restart ${SERVICE} >> ${APP_DIR}/logs/cron.log 2>&1 ${CRON_TAG}"
CRONTAB_TMP="$(mktemp)"
sudo -u "$RUN_USER" crontab -l 2>/dev/null | grep -v "${CRON_TAG}" > "$CRONTAB_TMP" || true
echo "$CRON_LINE" >> "$CRONTAB_TMP"
sudo -u "$RUN_USER" crontab "$CRONTAB_TMP"
rm -f "$CRONTAB_TMP"

echo
echo "=================================================="
echo "  部署完成（配置未填时会在第 5 步停下）"
echo "=================================================="
echo
echo "下一步："
echo "  1) 首次手动登录（systemd 里不能交互）："
echo "     cd $APP_DIR"
echo "     sudo -u $RUN_USER ./venv/bin/python tg_login.py"
echo
echo "  2) 验证测试网全链路（可选但强烈建议）："
echo "     sudo -u $RUN_USER ./venv/bin/python testnet_e2e.py --mode full  --symbol GRASSUSDT --side short --wait 8"
echo "     sudo -u $RUN_USER ./venv/bin/python testnet_e2e.py --mode split --symbol GRASSUSDT --side short --wait 8"
echo
echo "  3) 启动："
echo "     sudo systemctl start $SERVICE"
echo "     sudo journalctl -u $SERVICE -f"
echo
echo "  4) 健康检查："
echo "     curl -s localhost:${HEALTH_PORT}/health"
echo
echo "  5) 定时任务："
echo "     sudo -u $RUN_USER crontab -l"
echo "=================================================="
