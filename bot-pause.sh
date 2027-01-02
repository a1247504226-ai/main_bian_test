#!/bin/bash
# ============================================================
# 实盘脚本统一停用 / 恢复（bot-pause.sh）
#
# 用法：
#   bot-pause.sh now     立即停用全部实盘（停服务、禁 timer、注释 cron、落标记）
#   bot-pause.sh resume  恢复停用前的全部实盘（读标记里的备份恢复）
#   bot-pause.sh status  查看当前是否处于停用状态
#
# 设计原则：
#   - 只停「跑钱」的部分，不删代码、不删配置、不删状态；
#   - 原 crontab 与 systemd 启用状态备份到 /var/lib/bot-pause/，resume 原样恢复；
#   - 停用后写标记 /var/lib/bot-pause/PAUSED，
#     bot-autorestore.sh 与 auto_update_all.sh 看到标记就不再自动补 cron / 拉起服务；
#   - 停用前检查两包是否有持仓：有持仓只停「开新仓」的入口并告警，不强行平仓；
#   - 幂等：重复执行 now 不会覆盖第一次的备份。
# ============================================================
set -u

STATE_DIR="/var/lib/bot-pause"
MARK="$STATE_DIR/PAUSED"
LOG="/var/log/bot-pause.log"
BASE="/home/botuser"

log() {
    local msg="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
    echo "$msg"
    echo "$msg" >> "$LOG" 2>/dev/null || true
}

# 当前生效的定时器/服务（停用清单，按依赖顺序）
SERVICES=(tradebot tradebot2)
TIMERS=(btc2x-main.timer tradebot-autoupdate.timer tradebot2-autoupdate.timer btc-strategy-autoupdate.timer)

# ---------- 持仓检查：只读，不下单 ----------
# 返回 0=无持仓（可停），1=有持仓，2=查询失败
check_positions() {
    local app="$1"
    local py="$app/venv/bin/python"
    local script="$app/deploy/has_positions.py"
    [ -x "$py" ] && [ -f "$script" ] || return 2
    ( cd "$app" && timeout 25 "$py" "$script" ) >/dev/null 2>&1
}

# ---------- 停用 ----------
do_pause() {
    mkdir -p "$STATE_DIR"
    chmod 700 "$STATE_DIR" 2>/dev/null || true
    if [ -f "$MARK" ]; then
        # 幂等：已停用过，但顺手补写 botuser 标记（防止旧版本漏写）
        [ -f "$BASE/.bot_pause_active" ] || { cp -f "$MARK" "$BASE/.bot_pause_active" 2>/dev/null || true; chown botuser:botuser "$BASE/.bot_pause_active" 2>/dev/null || true; chmod 644 "$BASE/.bot_pause_active" 2>/dev/null || true; }
        log "已在停用状态（$MARK 存在），跳过重复停用；如需恢复用 bot-pause.sh resume"
        return 0
    fi

    # 1) 持仓检查（仅提示，不阻断：有仓也不强平，只停开新仓入口）
    local has_pos=0
    local app
    for app in "$BASE/bot_ch1" "$BASE/bot_ch2"; do
        check_positions "$app"
        case $? in
            0) log "持仓检查 $(basename "$app")：无持仓" ;;
            1) has_pos=1; log "⚠ 持仓检查 $(basename "$app")：有持仓（不会强平；止损/止盈保护单仍在交易所生效）" ;;
            *) log "⚠ 持仓检查 $(basename "$app")：查询失败（按保守处理，仅停开新仓入口）" ;;
        esac
    done
    if [ "$has_pos" = "1" ]; then
        log "⚠ 检测到持仓：已挂的交易所条件单（止损/止盈）继续生效；本次只停新开仓，不市价平仓"
    fi

    # 2) 备份：crontab（botuser + root）+ 定时器启用状态
    if [ ! -f "$STATE_DIR/crontab.botuser.bak" ]; then
        crontab -l -u botuser > "$STATE_DIR/crontab.botuser.bak" 2>/dev/null || true
    fi
    if [ ! -f "$STATE_DIR/crontab.root.bak" ]; then
        crontab -l -u root > "$STATE_DIR/crontab.root.bak" 2>/dev/null || true
    fi
    {
        echo "# bot-pause timer enable-state backup $(date '+%F %T')"
        for t in "${TIMERS[@]}"; do
            printf 'timer %s %s\n' "$t" "$(systemctl is-enabled "$t" 2>/dev/null || true)"
        done
        for s in "${SERVICES[@]}"; do
            printf 'service %s %s\n' "$s" "$(systemctl is-enabled "$s" 2>/dev/null || true)"
        done
    } > "$STATE_DIR/enabled-state.bak"

    # 3) 停定时器（先停 timer，防止停服务后又被 timer 拉起）
    local t
    for t in "${TIMERS[@]}"; do
        if systemctl list-unit-files "$t" >/dev/null 2>&1; then
            systemctl disable --now "$t" >> "$LOG" 2>&1 || true
            log "已停用定时器 $t（disabled + stopped）"
        fi
    done

    # 4) 停常驻服务（先 disable 再 stop：开机不再自启；Restart=always 也会因 stop 而不重启）
    local s
    for s in "${SERVICES[@]}"; do
        systemctl disable --now "$s" >> "$LOG" 2>&1 || true
        log "已停用服务 $s（disabled + stopped）"
    done

    # 5) 注释 botuser / root crontab 中所有实盘相关任务
    #    保留：系统自带任务、futures_signal（研究工具，不碰钱）
    local f="$STATE_DIR/crontab.botuser.new"
    crontab -l -u botuser 2>/dev/null > "$f" || true
    if grep -qE 'tradebot|tradebot2|live_weekly_report|live-weekly-report' "$f"; then
        # 用 awk 注释（不用 sed 的 | 分隔符：cron 行里本身有 |，会和分隔符冲突）
        awk '/tradebot|tradebot2|live_weekly_report|live-weekly-report/ && !/^[[:space:]]*#/ {print "# [bot-pause] " $0; next} {print}' "$f" > "$f.2" && mv "$f.2" "$f"
        crontab -u botuser "$f" 2>> "$LOG" || true
        log "已注释 botuser crontab 中的实盘任务（healthcheck / 周报）"
    fi
    local fr="$STATE_DIR/crontab.root.new"
    crontab -l -u root 2>/dev/null > "$fr" || true
    if grep -qE 'btc_monitor|BTC_Strategy_DailyCheck' "$fr"; then
        awk '/btc_monitor|BTC_Strategy_DailyCheck/ && !/^[[:space:]]*#/ {print "# [bot-pause] " $0; next} {print}' "$fr" > "$fr.2" && mv "$fr.2" "$fr"
        crontab -u root "$fr" 2>> "$LOG" || true
        log "已注释 root crontab 中的 btc_monitor（BTC 日线策略）"
    fi

    # 6) 写停用标记（自愈脚本/自动更新看到它就不再拉起）
    #    标记放在 botuser 可读的 /home/botuser/.bot_pause_active（自愈脚本以 botuser 身份读得到），
    #    同时保留 root 侧的 /var/lib/bot-pause/PAUSED 作为权威记录。
    {
        echo "paused_at=$(date '+%F %T %Z')"
        echo "reason=user requested weekend pause"
        echo "has_positions=$has_pos"
    } > "$MARK"
    chmod 644 "$MARK" 2>/dev/null || true
    cp -f "$MARK" "$BASE/.bot_pause_active" 2>/dev/null || true
    chown botuser:botuser "$BASE/.bot_pause_active" 2>/dev/null || true
    chmod 644 "$BASE/.bot_pause_active" 2>/dev/null || true

    log "✅ 全部实盘已停用。代码/配置/state 均未删除，随时可用 bot-pause.sh resume 恢复"
}

# ---------- 恢复 ----------
do_resume() {
    if [ ! -f "$MARK" ]; then
        # 兼容：标记丢失但 botuser 标记还在时也允许恢复
        if [ ! -f "$BASE/.bot_pause_active" ]; then
            log "当前不是停用状态（无 $MARK），无需恢复"
            return 0
        fi
    fi

    # 1) 恢复 crontab（用备份覆盖回去；备份不存在则只取消注释）
    if [ -s "$STATE_DIR/crontab.botuser.bak" ]; then
        crontab -u botuser "$STATE_DIR/crontab.botuser.bak" 2>> "$LOG" && log "已恢复 botuser crontab（原样）"
    else
        crontab -l -u botuser 2>/dev/null | sed -E 's|^# \[bot-pause\] ||' > "$STATE_DIR/crontab.botuser.restore"
        crontab -u botuser "$STATE_DIR/crontab.botuser.restore" 2>> "$LOG" && log "已取消 botuser crontab 注释"
    fi
    if [ -s "$STATE_DIR/crontab.root.bak" ]; then
        crontab -u root "$STATE_DIR/crontab.root.bak" 2>> "$LOG" && log "已恢复 root crontab（原样）"
    else
        crontab -l -u root 2>/dev/null | sed -E 's|^# \[bot-pause\] ||' > "$STATE_DIR/crontab.root.restore"
        crontab -u root "$STATE_DIR/crontab.root.restore" 2>> "$LOG" && log "已取消 root crontab 注释"
    fi

    # 2) 按备份恢复 enabled 状态
    if [ -f "$STATE_DIR/enabled-state.bak" ]; then
        while read -r kind unit state; do
            case "$kind" in \#*|"") continue ;; esac
            [ "$state" = "enabled" ] && systemctl enable "$unit" >> "$LOG" 2>&1 && log "已 enable $unit"
        done < "$STATE_DIR/enabled-state.bak"
    fi

    # 3) 启动服务与定时器（只启动备份里原本 enabled 的，别把闲置的也拉起来）
    systemctl start tradebot tradebot2 >> "$LOG" 2>&1 || true
    for t in "${TIMERS[@]}"; do
        systemctl list-unit-files "$t" >/dev/null 2>&1 || continue
        if [ -f "$STATE_DIR/enabled-state.bak" ]; then
            # 备份里写的是 enabled 才启动（disabled 的保持原样）
            if grep -qE "^timer ${t} enabled$" "$STATE_DIR/enabled-state.bak"; then
                systemctl start "$t" >> "$LOG" 2>&1 || true
            fi
        else
            systemctl start "$t" >> "$LOG" 2>&1 || true
        fi
    done

    rm -f "$MARK" "$BASE/.bot_pause_active"
    log "✅ 已恢复停用前的全部实盘（服务/定时器/cron 按备份还原）。请检查 systemctl status tradebot tradebot2"
}

# ---------- 状态 ----------
do_status() {
    if [ -f "$MARK" ]; then
        echo "状态：已停用（PAUSED）"
        cat "$MARK"
    else
        echo "状态：运行中（未停用）"
    fi
    echo "--- services ---"
    systemctl is-active tradebot tradebot2 2>&1 | paste -d' ' - - 2>/dev/null || true
    echo "--- timers ---"
    for t in "${TIMERS[@]}"; do
        printf '%s: active=%s enabled=%s\n' "$t" "$(systemctl is-active "$t" 2>/dev/null)" "$(systemctl is-enabled "$t" 2>/dev/null)"
    done
}

case "${1:-status}" in
    now) do_pause ;;
    resume) do_resume ;;
    status) do_status ;;
    *) echo "用法: $0 {now|resume|status}"; exit 2 ;;
esac
