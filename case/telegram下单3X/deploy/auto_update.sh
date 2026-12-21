#!/usr/bin/env bash
# ============================================================
# 每天凌晨自动从 GitHub 拉最新代码并重启服务
#
# 设计原则（针对实盘机器人）：
#   1. session / .env.bot / state / logs 在 .gitignore 里，git 永远不会碰
#   2. 有持仓时跳过（持仓中重启有风险，等下次）
#   3. 工作区有未提交改动时跳过（绝不覆盖本地调参）
#   4. 拉下来先编译校验，不过就回滚
#   5. 重启后做健康检查，不过就回滚 + 再重启
#   6. 全程写日志，出问题能查
#
# 用法（由 systemd timer 以 root 调用）：
#   bash deploy/auto_update.sh
#
# 手动执行：
#   sudo bash deploy/auto_update.sh
# ============================================================
set -uo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(stat -c '%U' "$APP_DIR")}"
BRANCH="${AUTO_UPDATE_BRANCH:-bot_ch1}"
LOG_DIR="$APP_DIR/logs"
LOG="$LOG_DIR/autoupdate.log"
LOCK="/tmp/autoupdate_$(basename "$APP_DIR").lock"

mkdir -p "$LOG_DIR"
touch "$LOG" 2>/dev/null || true
chown "$RUN_USER":"$RUN_USER" "$LOG" 2>/dev/null || true

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; echo "$*"; }

# 防止两个 timer 同时跑（手动 + 定时）
exec 9>"$LOCK"
if ! flock -n 9; then
    log "已有一个更新在跑，退出"
    exit 0
fi

# 读本频道服务名与端口
read_yaml() {
    grep -E "^$1:" "$APP_DIR/config.yaml" 2>/dev/null | head -1 \
        | sed -E 's/^[^:]*:[[:space:]]*//' | tr -d '"'\''' || true
}
SERVICE="$(read_yaml service_name)"; [ -n "$SERVICE" ] || SERVICE="tradebot"
PORT="$(read_yaml health_port)";     [ -n "$PORT" ] || PORT="8080"

log "===== 开始检查更新 ($APP_DIR, 服务 $SERVICE) ====="

# ---------- 0. 必须是 git 仓库 ----------
if [ ! -d "$APP_DIR/.git" ]; then
    log "不是 git 仓库，跳过。先按手册初始化：git init && git remote add origin ..."
    exit 0
fi

git_c() {
    # root 在用户目录跑 git 会报 dubious ownership，显式声明
    sudo -u "$RUN_USER" git -c safe.directory="$APP_DIR" -C "$APP_DIR" "$@"
}

# ---------- 1. 有持仓就跳过 ----------
if [ -x "$APP_DIR/venv/bin/python" ]; then
    if ! "$APP_DIR/venv/bin/python" "$APP_DIR/deploy/has_positions.py"; then
        log "有持仓或查询失败 → 跳过本次更新（等下一个凌晨）"
        exit 0
    fi
else
    log "venv 不存在，跳过（先跑 setup_full.sh）"
    exit 0
fi

# ---------- 1.5 config.yaml 被 git 追踪检测（2026-12-14 P0）----------
# 若远端历史仍追踪 config.yaml：用户改 false 后工作区 dirty → 更新静默跳过；
# reset 还会把主网配置覆盖回 true → bot 在测试网空转、永远不下单。
# 不自动改 git 状态（风险大），直接告警并跳过，让用户按手册 P0 步骤修。
if [ -n "$(git_c ls-files config.yaml)" ]; then
    log "❌ P0：config.yaml 仍被 git 追踪！更新暂停以免覆盖主网配置。"
    log "   修复：按手册 12.3 —— reset 后 vi config.yaml 改 false，"
    log "   再执行 git rm --cached config.yaml && git commit，两端都要做。"
    exit 0
fi

# ---------- 2. 工作区必须干净 ----------
DIRTY="$(git_c status --porcelain)"
if [ -n "$DIRTY" ]; then
    log "工作区有未提交改动，跳过（避免覆盖本地调参）："
    echo "$DIRTY" | head -10 >> "$LOG"
    exit 0
fi

# ---------- 3. 拉取并比较 ----------
OLD="$(git_c rev-parse HEAD 2>/dev/null || echo '')"
if [ -z "$OLD" ]; then
    log "拿不到本地 commit，跳过"
    exit 0
fi

if ! git_c fetch --quiet origin "$BRANCH" 2>>"$LOG"; then
    log "git fetch 失败（网络/凭据），跳过"
    exit 0
fi

NEW="$(git_c rev-parse "origin/$BRANCH" 2>/dev/null || echo '')"
if [ -z "$NEW" ]; then
    log "远端没有分支 $BRANCH，跳过"
    exit 0
fi

if [ "$OLD" = "$NEW" ]; then
    log "已是最新 ${OLD:0:8}，无需更新"
    exit 0
fi

log "发现新版本 ${OLD:0:8} → ${NEW:0:8}"
git_c log --oneline "$OLD..$NEW" | head -20 >> "$LOG"

# ---------- 4. 只允许快进 ----------
if ! git_c merge --ff-only "origin/$BRANCH" >>"$LOG" 2>&1; then
    log "无法快进合并（本地可能分叉），已中止。请手动处理"
    git_c merge --abort >/dev/null 2>&1 || true
    exit 1
fi

# ---------- 5. 编译校验 ----------
# 2026-12-13：只编译 bot 自己的 .py（顶层），不扫 venv/（几千个第三方
# 文件，慢且可能因无关包语法误判导致回滚）。用 git 只看本次变更的 py。
_CHANGED_PY="$(git_c diff --name-only "$OLD" "$NEW" | grep -E '^[^/]+\.py$' || true)"
if [ -n "$_CHANGED_PY" ]; then
  _compile_ok=1
  while IFS= read -r _f; do
    [ -f "$APP_DIR/$_f" ] || continue
    "$APP_DIR/venv/bin/python" -m py_compile "$APP_DIR/$_f" 2>>"$LOG" || _compile_ok=0
  done <<< "$_CHANGED_PY"
else
  _compile_ok=1
fi
if [ "$_compile_ok" -ne 1 ]; then
    log "❌ 新代码编译失败，回滚到 ${OLD:0:8}"
    git_c reset --hard "$OLD" >>"$LOG" 2>&1
    exit 1
fi

# ---------- 6. 依赖是否变化 ----------
if git_c diff --name-only "$OLD" "$NEW" | grep -q '^requirements.txt$'; then
    log "requirements.txt 有变化，安装依赖"
    if ! sudo -u "$RUN_USER" "$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt" >>"$LOG" 2>&1; then
        log "❌ 依赖安装失败，回滚"
        git_c reset --hard "$OLD" >>"$LOG" 2>&1
        exit 1
    fi
fi

# ---------- 7. 重启 + 健康检查 ----------
if ! systemctl is-active --quiet "$SERVICE"; then
    log "服务当前未运行，代码已更新，不自动启动（避免意外开仓）"
    exit 0
fi

log "重启 $SERVICE"
if ! systemctl restart "$SERVICE"; then
    log "❌ 重启失败，回滚到 ${OLD:0:8}"
    git_c reset --hard "$OLD" >>"$LOG" 2>&1
    systemctl restart "$SERVICE" || true
    exit 1
fi

# 最多等 45 秒，每 3 秒探一次
HEALTH_OK=0
for i in $(seq 1 15); do
    sleep 3
    if curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
        HEALTH_OK=1
        break
    fi
done

if [ "$HEALTH_OK" != "1" ]; then
    log "❌ 新版本健康检查失败（端口 $PORT），回滚到 ${OLD:0:8}"
    git_c reset --hard "$OLD" >>"$LOG" 2>&1
    systemctl restart "$SERVICE" || true
    sleep 8
    if curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
        log "已回滚并恢复正常（旧版本 ${OLD:0:8}）"
    else
        log "🚨 回滚后仍不健康，请立即人工介入：journalctl -u $SERVICE -n 100"
    fi
    exit 1
fi

log "✅ 更新成功：${NEW:0:8}，服务已重启且健康检查通过"
exit 0
