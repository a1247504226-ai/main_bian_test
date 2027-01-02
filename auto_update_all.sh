#!/usr/bin/env bash
# ============================================================
# 一次 clone 仓库，更新四个白名单（每天 07:30 由 systemd timer 调用）
#
# 仓库: git@github.com:a1247504226-ai/main_bian_test.git (master 分支)
#   case/telegram下单3X/          -> /home/botuser/bot_ch1 (tradebot)
#   case/telegram2下单3X/         -> /home/botuser/bot_ch2 (tradebot2)
#   case/历史回测-动量反弹多空2X/ -> /opt/btc_strategy (btc_strategy)
#   live_weekly_report.py（根目录）-> /home/botuser/live_weekly_report.py (cron 周报)
#
# 相比旧版（多个 timer 各 clone 一次整个仓库），本版只 clone 一次，
# 低配 1 核 2G 机器上省去重复 clone 开销。
#
# 安全设计：
#   1. 只覆盖代码文件，绝不碰 .env.bot / config.yaml / *.session /
#      state/ / logs/ / venv/（这些是本机专属，仓库里也没有）
#   2. 每个频道各自判断：有持仓则跳过该频道（重启会打断仓位管理）
#   3. 每个频道各自编译校验，通过才替换；失败不动该频道现有代码
#   4. 各自重启 + 健康检查
#   5. 全程写日志：两频道 logs/autoupdate.log、BTC 策略 autoupdate.log、
#      周报脚本 live_report_autoupdate.log（互相独立，不污染其他日志）
# ============================================================
set -uo pipefail

RUN_USER="botuser"
BASE="/home/botuser"
REPO="git@github.com:a1247504226-ai/main_bian_test.git"
BRANCH="master"
LOCK="/tmp/autoupdate_all.lock"

exec 9>"$LOCK"
if ! flock -n 9; then
    echo "已有一个更新在跑，退出"
    exit 0
fi

echo "===== 开始检查更新（一次拉取，四个白名单）====="

# 停用模式（bot-pause.sh now 写的标记）：只同步代码，不重启任何服务。
# 这样停用期间代码仍保持最新，但不会因为「发现代码变化 -> 重启 tradebot」把实盘又拉起来。
PAUSE_FLAG="$BASE/.bot_pause_active"
if [ -f "$PAUSE_FLAG" ]; then
    PAUSE_MODE=1
    echo "[bot-pause] 检测到停用标记 $PAUSE_FLAG：本次只同步代码，不重启服务"
else
    PAUSE_MODE=0
fi

# ---------- 1. 一次 clone 到临时目录 ----------
TMP="$(mktemp -d)"
chmod 777 "$TMP"
trap 'rm -rf "$TMP"' EXIT

if ! sudo -u "$RUN_USER" git clone --depth 1 --branch "$BRANCH" "$REPO" "$TMP/repo" >>"$BASE/bot_ch1/logs/autoupdate.log" 2>&1; then
    echo "git clone 失败（网络/密钥/分支），跳过"
    exit 0
fi

# ---------- 2. 逐频道处理 ----------
# 格式: 部署目录名:仓库内的子目录路径
for PAIR in "bot_ch1:case/telegram下单3X" "bot_ch2:case/telegram2下单3X"; do
    SUBDIR="${PAIR%%:*}"
    REPO_SUB="${PAIR##*:}"
    APP_DIR="$BASE/$SUBDIR"
    SRC="$TMP/repo/$REPO_SUB"
    LOG_DIR="$APP_DIR/logs"
    LOG="$LOG_DIR/autoupdate.log"
    mkdir -p "$LOG_DIR"
    touch "$LOG" 2>/dev/null || true
    chown "$RUN_USER":"$RUN_USER" "$LOG" 2>/dev/null || true

    log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] [$SUBDIR] $*" >> "$LOG"; echo "[$SUBDIR] $*"; }

    log "===== 开始检查更新 ($APP_DIR <- 仓库/$REPO_SUB) ====="

    if [ ! -x "$APP_DIR/venv/bin/python" ]; then
        log "venv 不存在，跳过"
        continue
    fi
    if [ ! -d "$SRC" ]; then
        log "仓库里没有 $REPO_SUB/ 目录，跳过"
        continue
    fi

    read_yaml() {
        grep -E "^$1:" "$APP_DIR/config.yaml" 2>/dev/null | head -1 \
            | sed -E 's/^[^:]*:[[:space:]]*//' | tr -d '"'\''' || true
    }
    SERVICE="$(read_yaml service_name)"; [ -n "$SERVICE" ] || SERVICE="$SUBDIR"

    # 有持仓就跳过该频道
    if ! sudo -u "$RUN_USER" "$APP_DIR/venv/bin/python" "$APP_DIR/deploy/has_positions.py"; then
        log "有持仓或查询失败 → 跳过本频道更新"
        continue
    fi

    # 找代码文件（排除本机专属）
    CHANGED="$(cd "$SRC" && find . -type f \
        ! -path './.git/*' \
        ! -name '.env.bot' ! -name '.env.bot.local' ! -name 'config.yaml' \
        ! -name '*.session' ! -name '*.session-journal' \
        ! -path './state/*' ! -path './logs/*' ! -path './venv/*' \
        ! -name '.binance_weight_book.json' ! -name '*.lock' \
        | sed 's|^\./||' | sort)"

    if [ -z "$CHANGED" ]; then
        log "仓库子目录里没有可更新的文件，跳过"
        continue
    fi

    # 复制到暂存区 + 编译校验
    STAGE="$TMP/stage_$SUBDIR"
    mkdir -p "$STAGE"
    cd "$SRC"
    echo "$CHANGED" | while IFS= read -r f; do
        mkdir -p "$STAGE/$(dirname "$f")"
        cp -p "$f" "$STAGE/$f" 2>/dev/null || true
    done

    _compile_ok=1
    while IFS= read -r f; do
        case "$f" in
            *.py) "$APP_DIR/venv/bin/python" -m py_compile "$STAGE/$f" 2>>"$LOG" || _compile_ok=0 ;;
        esac
    done <<< "$CHANGED"

    if [ "$_compile_ok" -ne 1 ]; then
        log "新代码编译失败，不动本频道现有代码"
        continue
    fi

    # 内容比对
    DIFF=0
    while IFS= read -r f; do
        if [ ! -f "$APP_DIR/$f" ] || ! cmp -s "$STAGE/$f" "$APP_DIR/$f"; then
            DIFF=1
            break
        fi
    done <<< "$CHANGED"

    if [ "$DIFF" -eq 0 ]; then
        log "代码已是最新，无需更新"
        continue
    fi

    log "发现代码变化，准备更新 $(echo "$CHANGED" | wc -l) 个文件"
    while IFS= read -r f; do
        mkdir -p "$APP_DIR/$(dirname "$f")"
        cp -p "$STAGE/$f" "$APP_DIR/$f" 2>/dev/null || true
    done <<< "$CHANGED"
    chown -R "$RUN_USER":"$RUN_USER" "$APP_DIR" 2>/dev/null || true
    log "代码文件已替换（.env.bot / config.yaml / session / state 均未动）"

    # 重启 + 健康检查
    if [ "${PAUSE_MODE:-0}" = "1" ]; then
        log "停用模式：代码已更新，不重启 $SERVICE（bot-pause 停用中）"
        continue
    fi
    if ! systemctl is-active --quiet "$SERVICE"; then
        log "服务当前未运行，代码已更新，不自动启动（避免意外开仓）"
        continue
    fi
    log "重启 $SERVICE"
    if ! systemctl restart "$SERVICE"; then
        log "重启失败，请人工检查：journalctl -u $SERVICE -n 100"
        continue
    fi

    HEALTH_OK=0
    PORT="$(read_yaml health_port)"; [ -n "$PORT" ] || PORT="8080"
    for i in $(seq 1 15); do
        sleep 3
        if curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
            HEALTH_OK=1
            break
        fi
    done
    if [ "$HEALTH_OK" != "1" ]; then
        log "🚨 更新后健康检查失败，请立即人工介入：journalctl -u $SERVICE -n 100"
    else
        log "✅ 更新成功：代码来自仓库 $BRANCH/$REPO_SUB，服务已重启且健康检查通过"
    fi
done

# ---------- 3. BTC 策略（复用本次 clone，独立白名单，保护主网配置）----------
# 说明：本策略原由独立的 07:50 timer 更新，现已并入本脚本（07:30 一次 clone 更新三处）。
#       btc-strategy-autoupdate.timer 已停，避免两套机制并存。
BTC_APP="/opt/btc_strategy"
BTC_SRC="$TMP/repo/case/历史回测-动量反弹多空2X"
BTC_LOG="$BTC_APP/autoupdate.log"
BTC_SUB="btc_strategy"
BTC_MARK='BTC_STRATEGY_MARK_V2'

btc_log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] [$BTC_SUB] $*" >> "$BTC_LOG" 2>/dev/null; echo "[$BTC_SUB] $*"; }

btc_log "===== 开始检查更新 ($BTC_APP <- 仓库/case/历史回测-动量反弹多空2X) ====="

if [ ! -d "$BTC_SRC" ]; then
    btc_log "仓库里没有策略子目录，跳过"
else
    # 回退保护：服务器已含 Bug90/91 修复标记、仓库仍是旧版时，跳过覆盖并告警，
    # 防止仓库旧代码把服务器上的修复冲掉。等修复 push 到仓库后两边标记一致，
    # 自动恢复正常更新（无需再改本脚本）。
    BTC_STALE=0
    for f in btc_monitor.py btc_trade.py; do
        if grep -Fq "$BTC_MARK" "$BTC_APP/$f" 2>/dev/null; then
            grep -Fq "$BTC_MARK" "$BTC_SRC/$f" 2>/dev/null || BTC_STALE=1
        fi
    done
    if [ "$BTC_STALE" -eq 1 ]; then
        btc_log "⚠ 仓库版比服务器旧（本地 Bug90/91 修复尚未 push）→ 跳过本策略，避免回退"
        btc_log "  需 push 到仓库：btc_monitor.py / btc_trade.py / 会话交接_完整提示词.md"
    else
        BTC_WHITELIST=(btc_monitor.py btc_strategy.py btc_trade.py daily_check.sh install.sh place_order.sh Linux部署手册.md 会话交接_完整提示词.md)
        BTC_STAGE="$TMP/stage_btc_strategy"
        mkdir -p "$BTC_STAGE"
        ( cd "$BTC_SRC" && for f in "${BTC_WHITELIST[@]}"; do [ -f "$f" ] && cp -p "$f" "$BTC_STAGE/$f" 2>/dev/null || true; done )
        _btc_compile=1
        for f in btc_monitor.py btc_strategy.py btc_trade.py; do
            [ -f "$BTC_STAGE/$f" ] && python3 -m py_compile "$BTC_STAGE/$f" 2>>"$BTC_LOG" || _btc_compile=0
        done
        if [ "$_btc_compile" -ne 1 ]; then
            btc_log "新代码 py_compile 失败，保持现有代码不变"
        else
            _btc_diff=0
            for f in "${BTC_WHITELIST[@]}"; do
                [ -f "$BTC_STAGE/$f" ] || continue
                if [ ! -f "$BTC_APP/$f" ]; then
                    _btc_diff=1; break
                fi
                if ! cmp -s "$BTC_STAGE/$f" "$BTC_APP/$f"; then
                    _btc_diff=1; break
                fi
            done
            if [ "$_btc_diff" -eq 0 ]; then
                btc_log "代码已是最新，无需更新"
            else
                _btc_n=0
                for f in "${BTC_WHITELIST[@]}"; do
                    if [ -f "$BTC_STAGE/$f" ] && cp -p "$BTC_STAGE/$f" "$BTC_APP/$f" 2>/dev/null; then
                        _btc_n=$((_btc_n+1)); btc_log "  更新 $f"
                    fi
                done
                chmod +x "$BTC_APP"/*.sh 2>/dev/null || true
                for f in daily_check.sh install.sh place_order.sh; do sed -i 's/\r$//' "$BTC_APP/$f" 2>/dev/null || true; done
                btc_log "已更新 $_btc_n 个文件（monitor_config.json / data / state / csv / log 均未动）"
            fi
            btc_log "保护校验：config mtime=$(stat -c %y "$BTC_APP/monitor_config.json" 2>/dev/null) K线=$(wc -l < "$BTC_APP/data/BTCUSDT_1d.csv" 2>/dev/null)行"
            # 快照打回时补回守卫脚本自身（单源：仓库根目录）
            if [ ! -f /home/botuser/btc_strategy_config_guard.py ] && [ -f "$TMP/repo/btc_strategy_config_guard.py" ]; then
                cp "$TMP/repo/btc_strategy_config_guard.py" /home/botuser/btc_strategy_config_guard.py
                chmod 755 /home/botuser/btc_strategy_config_guard.py
                btc_log "已从 master 补回 btc_strategy_config_guard.py"
            fi
            # 防快照回滚自愈：只同步白名单参数，绝不触碰主网密钥/邮箱/数据
            python3 /home/botuser/btc_strategy_config_guard.py "$BTC_APP/monitor_config.json" "$BTC_SRC/monitor_config.example.json" >>"$BTC_LOG" 2>&1 \
                && btc_log "配置自愈校验完成" || btc_log "⚠ 配置自愈校验异常，请人工检查"
        fi
    fi
fi


# ---------- 4. 真实账户周报脚本（独立白名单，仅更新 live_weekly_report.py）----------
# 说明：本脚本由 cron 每周日 20:00 触发（0 20 * * 0 ... live_weekly_report.py --send），
#       不属于任何常驻服务；仅同步仓库根目录的 live_weekly_report.py 到 /home/botuser/，
#       不动 cron、不动 bot_ch1/bot_ch2/btc_strategy 三个策略及其 data/state/config。
LR_APP="/home/botuser"
LR_NAME="live_weekly_report.py"
LR_SRC="$TMP/repo/$LR_NAME"
LR_DST="$LR_APP/$LR_NAME"
LR_LOG="$LR_APP/live_report_autoupdate.log"
LR_SUB="live_weekly_report"

lr_log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] [$LR_SUB] $*" >> "$LR_LOG" 2>/dev/null; echo "[$LR_SUB] $*"; }

lr_log "===== 开始检查更新 ($LR_DST <- 仓库/$LR_NAME) ====="

if [ ! -f "$LR_SRC" ]; then
    lr_log "仓库根目录没有 $LR_NAME，跳过"
else
    LR_STAGE="$TMP/stage_live_report"
    mkdir -p "$LR_STAGE"
    cp -p "$LR_SRC" "$LR_STAGE/$LR_NAME" 2>/dev/null || true
    if ! python3 -m py_compile "$LR_STAGE/$LR_NAME" 2>>"$LR_LOG"; then
        lr_log "新代码 py_compile 失败，保持现有脚本不变"
    elif [ -f "$LR_DST" ] && cmp -s "$LR_STAGE/$LR_NAME" "$LR_DST"; then
        lr_log "脚本已是最新，无需更新"
    else
        # 替换前备份旧版（仅保留最近 3 份 .bak-时间戳）
        if [ -f "$LR_DST" ]; then
            cp -p "$LR_DST" "$LR_DST.bak-$(date '+%Y%m%d-%H%M%S')" 2>/dev/null || true
            ls -1t "$LR_DST".bak-[0-9]* 2>/dev/null | tail -n +4 | xargs -r rm -f
        fi
        # 同目录临时文件 + mv 原子替换，避免 cron 恰好读到写一半的文件
        cp -p "$LR_STAGE/$LR_NAME" "$LR_APP/.${LR_NAME}.autoupdate.tmp" 2>/dev/null && \
            mv -f "$LR_APP/.${LR_NAME}.autoupdate.tmp" "$LR_DST" 2>/dev/null
        chmod 755 "$LR_DST" 2>/dev/null || true
        chown "$RUN_USER":"$RUN_USER" "$LR_DST" 2>/dev/null || true
        lr_log "已更新 $LR_NAME（来源 仓库 $BRANCH 根目录；cron / 三个策略 / data 均未动）"
    fi
fi

# [2026-12-30] 本块**仍然停用**，等人工确认后再启用。
#
# 停用的原因（2026-12-28 起）原为：仓库里是「收编主网实盘代码」提交(096301f)
# 之后的旧版 —— 缺 load_key_file / Algo 止损条件单 / sync_state 状态机下单，
# 在 state=flat 时会把主网 2X 实盘代码覆盖回旧版，导致 hourly timer 失败。
# 主网 2X 现由本地 _deploy_main 手动同步。
#
# 2026-12-30 已把仓库代码恢复为完整主网版并修好行情源路径，同时在本块内补了
# **能力差异守卫**（见 B2X_CAP_MARKERS）：服务器上的代码若含有仓库没有的能力
# 标记（深跌过滤 / 逆行保护 / 权益回撤闸等），说明服务器比仓库新 ——
# 这时跳过覆盖并告警，避免「用旧代码覆盖服务器新代码」再次发生。
#
# ⚠ 为什么仍不启用：服务器上的 btc_2x_main 是本策略**唯一在跑真钱**的副本，
#   而仓库版本是否真的等价于服务器版本，尚未在服务器上核对过。
#   启用前请先在服务器执行：
#       grep -inE 'deep_drop|drop_pct|margin_loss|equity_dd|深跌' \
#            /home/botuser/btc_2x_main/{trade,exchange,live_monitor,run_live}.py
#   若有输出（服务器含仓库没有的能力）→ 保持停用，先把服务器版本回流仓库；
#   若无输出（两边一致）→ 可把下面的 B2X_ENABLED 改为 true。
#
B2X_ENABLED=0

# ---------- 5. BTC 2X 主网实盘脚本（独立白名单，仅更新 4 个代码文件）----------
# 说明：/home/botuser/btc_2x_main 由 btc2x-main.timer 每小时 :01 触发 run_live.py --once
#       （主网真实下单），源码唯一维护源 = 仓库 case/历史回测-加杠杆2X/live/。
#       只覆盖 4~5 个 .py，绝不碰 config.json / .env.subaccount（主网密钥）/
#       state.json / autotrade_state.json / *.log；有持仓时跳过，避免打断。
B2X_APP="/home/botuser/btc_2x_main"
B2X_SRC="$TMP/repo/case/历史回测-加杠杆2X/live"
B2X_LOG="$B2X_APP/autoupdate.log"
B2X_SUB="btc_2x_main"
B2X_WHITELIST=(run_live.py trade.py exchange.py live_monitor.py)

# 能力标记：服务器若有、仓库没有 => 服务器更新，禁止覆盖（防降级）
B2X_CAP_MARKERS=(深跌 deep_drop drop_pct margin_loss_stop equity_dd 反向保护 逆行)

b2x_log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] [$B2X_SUB] $*" >> "$B2X_LOG" 2>/dev/null; echo "[$B2X_SUB] $*"; }

if [ "$B2X_ENABLED" != "1" ]; then
    b2x_log "本块已停用（B2X_ENABLED=0）：主网 2X 代码不自动更新，等人工确认后再启用"
else

b2x_log "===== 开始检查更新 ($B2X_APP <- 仓库/case/历史回测-加杠杆2X/live) ====="

if [ ! -d "$B2X_SRC" ]; then
    b2x_log "仓库里没有该策略子目录，跳过"
else
    # 有持仓就跳过（读 state.json 的 mode，避免更新打断仓位管理）
    B2X_MODE="$(python3 -c "import json;print(json.load(open('$B2X_APP/state.json')).get('mode','flat'))" 2>/dev/null)"
    if [ -z "$B2X_MODE" ]; then
        b2x_log "state.json 读取失败：保守跳过本策略更新（避免未知持仓状态下替换代码）"
    elif [ "$B2X_MODE" != "flat" ]; then
        b2x_log "当前有持仓（mode=$B2X_MODE）→ 跳过本策略更新"
    else
        B2X_STAGE="$TMP/stage_btc_2x_main"
        mkdir -p "$B2X_STAGE"
        ( cd "$B2X_SRC" && for f in "${B2X_WHITELIST[@]}"; do [ -f "$f" ] && cp -p "$f" "$B2X_STAGE/$f" 2>/dev/null || true; done )
        _b2x_compile=1
        for f in "${B2X_WHITELIST[@]}"; do
            [ -f "$B2X_STAGE/$f" ] && python3 -m py_compile "$B2X_STAGE/$f" 2>>"$B2X_LOG" || _b2x_compile=0
        done
        if [ "$_b2x_compile" -ne 1 ]; then
            b2x_log "新代码 py_compile 失败，保持现有代码不变"
        else
            # [防降级守卫] 服务器上的代码若含有「仓库没有」的能力标记，
            # 说明服务器比仓库新（主网 2X 曾由本地 _deploy_main 手动同步过）。
            # 这时用仓库代码覆盖 = 把新能力抹掉，正是当初停用本块的原因。
            # 检测到就跳过覆盖并告警，等服务器版本回流仓库后自动恢复正常更新。
            _b2x_stale=""
            for f in "${B2X_WHITELIST[@]}"; do
                [ -f "$B2X_APP/$f" ] || continue
                [ -f "$B2X_STAGE/$f" ] || continue
                for mk in "${B2X_CAP_MARKERS[@]}"; do
                    # 用 -i（大小写不敏感）：服务器代码里可能是 DEEP_DROP_PCT 这类大写常量，
                    # 用大小写敏感的 grep 会漏判，导致守卫失效、照样覆盖降级。
                    if grep -qiF "$mk" "$B2X_APP/$f" 2>/dev/null && \
                       ! grep -qiF "$mk" "$B2X_STAGE/$f" 2>/dev/null; then
                        _b2x_stale="$f:$mk"
                        break
                    fi
                done
                [ -n "$_b2x_stale" ] && break
            done
            if [ -n "$_b2x_stale" ]; then
                b2x_log "⚠ 服务器版含仓库没有的能力（$_b2x_stale）→ 判定服务器更新，跳过覆盖"
                b2x_log "  需把服务器版本同步回仓库 case/历史回测-加杠杆2X/live/ 后再启用自动更新"
            else
            _b2x_diff=0
            for f in "${B2X_WHITELIST[@]}"; do
                [ -f "$B2X_STAGE/$f" ] || continue
                if [ ! -f "$B2X_APP/$f" ] || ! cmp -s "$B2X_STAGE/$f" "$B2X_APP/$f"; then
                    _b2x_diff=1; break
                fi
            done
            if [ "$_b2x_diff" -eq 0 ]; then
                b2x_log "代码已是最新，无需更新"
            else
                _b2x_n=0
                for f in "${B2X_WHITELIST[@]}"; do
                    if [ -f "$B2X_STAGE/$f" ] && cp -p "$B2X_STAGE/$f" "$B2X_APP/.${f}.autoupdate.tmp" 2>/dev/null && \
                       mv -f "$B2X_APP/.${f}.autoupdate.tmp" "$B2X_APP/$f" 2>/dev/null; then
                        _b2x_n=$((_b2x_n+1)); b2x_log "  更新 $f"
                    fi
                done
                chown -R "$RUN_USER":"$RUN_USER" "$B2X_APP" 2>/dev/null || true
                b2x_log "已更新 $_b2x_n 个文件（config.json / .env.subaccount / state.json / log 均未动）"
            fi
            fi
        fi
    fi
fi

fi   # B2X_ENABLED

echo "===== 本次更新检查完成 ====="
