#!/bin/bash
# 快照打回自愈（2026-12-28；2026-12-31 修：BTC 定时任务 08:02 -> 08:01，并清理重复条目）
# 场景：VPS 误恢复快照会把 /etc/systemd、crontab、本机 auto_update_all.sh 与 bot 代码
#       一起打回旧版。本脚本由【开机自启】和【每天 07:30 定时拉取】共同调用：
#   1. 从 GitHub master 恢复本机 auto_update_all.sh 与 bot-autorestore.sh 自身（单源，快照打不回）
#   2. 补回缺失的核心 crontab（不动其它 cron 行），并清掉历史遗留的 08:02 重复条目
#   3. 执行 auto_update_all.sh 对齐五个脚本代码（不碰 config/密钥/state/log）
# 所有操作幂等，可反复执行。
set -u

REPO="git@github.com:a1247504226-ai/main_bian_test.git"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# 1) 自愈 auto_update_all.sh 与自身（botuser 持有 GitHub deploy key）
if sudo -u botuser git clone --depth 1 --branch master "$REPO" "$TMP/repo" >/dev/null 2>&1; then
    if [ -f "$TMP/repo/auto_update_all.sh" ]; then
        if ! cmp -s "$TMP/repo/auto_update_all.sh" /home/botuser/auto_update_all.sh; then
            cp "$TMP/repo/auto_update_all.sh" /home/botuser/auto_update_all.sh
            chown botuser:botuser /home/botuser/auto_update_all.sh
            chmod 755 /home/botuser/auto_update_all.sh
            echo "[bot-autorestore] auto_update_all.sh 已从 master 恢复"
        fi
    fi
    if [ -f "$TMP/repo/bot-autorestore.sh" ]; then
        if ! cmp -s "$TMP/repo/bot-autorestore.sh" /usr/local/bin/bot-autorestore.sh; then
            cp "$TMP/repo/bot-autorestore.sh" /usr/local/bin/bot-autorestore.sh
            chmod 755 /usr/local/bin/bot-autorestore.sh
            echo "[bot-autorestore] bot-autorestore.sh 自身已从 master 恢复"
        fi
    fi
else
    echo "[bot-autorestore] 警告：无法 clone master，跳过脚本自愈（仍继续补 cron / 同步）"
fi

# 2) 补回缺失的核心 crontab（逐行精确匹配，保留其他 cron）
ensure_cron() {
    local user="$1" line="$2"
    if crontab -l -u "$user" 2>/dev/null | grep -Fqx "$line"; then
        return 0
    fi
    local f="$TMP/cron_${user}"
    crontab -l -u "$user" 2>/dev/null > "$f" || true
    echo "$line" >> "$f"
    crontab -u "$user" "$f"
    echo "[bot-autorestore] 已补回 $user cron: ${line:0:60}..."
}

ensure_cron botuser '0 9 * * * systemctl is-active --quiet tradebot || systemctl restart tradebot >> /home/botuser/bot_ch1/logs/cron.log 2>&1 # tradebot-healthcheck'
ensure_cron botuser '0 9 * * * systemctl is-active --quiet tradebot2 || systemctl restart tradebot2 >> /home/botuser/bot_ch2/logs/cron.log 2>&1 # tradebot2-healthcheck'
ensure_cron botuser '0 20 * * 0 cd /home/botuser && /usr/bin/python3 /home/botuser/live_weekly_report.py --send >> /home/botuser/live_report.log 2>&1 # live-weekly-report'
ensure_cron root "1 8 * * * cd '/opt/btc_strategy' && '/usr/bin/python3' btc_monitor.py >> '/opt/btc_strategy/cron.log' 2>&1  # BTC_Strategy_DailyCheck"

# 2.5) 清掉历史遗留的 08:02 重复条目（旧版脚本写死 2 8，会与 1 8 并存每天跑两遍）
if crontab -l -u root 2>/dev/null | grep -q '^1 8 \* \* \* .*BTC_Strategy_DailyCheck'; then
    if crontab -l -u root 2>/dev/null | grep -q '^2 8 \* \* \* .*BTC_Strategy_DailyCheck'; then
        crontab -l -u root 2>/dev/null | grep -v '^2 8 \* \* \* .*BTC_Strategy_DailyCheck' > "$TMP/cron_root_clean"
        crontab -u root "$TMP/cron_root_clean"
        echo "[bot-autorestore] 已清理重复的 08:02 cron 条目（保留 08:01）"
    fi
fi

# 3) 执行代码同步（排除法/白名单，不碰 config/密钥/state/log）
/bin/bash /home/botuser/auto_update_all.sh
