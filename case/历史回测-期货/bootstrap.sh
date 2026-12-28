#!/bin/bash
# 期货信号 · 开机自愈与定时任务安装脚本
# 幂等：重复执行不会重复添加 cron，也不会覆盖已有数据。
# 用途：1) 开机 @reboot 自动补齐环境/定时任务  2) 快照回滚后一键重部署调用

cd /home/botuser/futures_signal || exit 1
mkdir -p data logs

# ── 1. 保证 Python 环境 ──────────────────────────────────────────
if [ ! -x .venv/bin/python ]; then
    echo "[$(date)] 重建 venv" >> logs/boot.log
    python3 -m venv .venv || exit 1
    .venv/bin/pip install -q --upgrade pip >> logs/boot.log 2>&1
    .venv/bin/pip install -q akshare >> logs/boot.log 2>&1
fi
.venv/bin/python -c 'import akshare' 2>/dev/null || {
    echo "[$(date)] 补装 akshare" >> logs/boot.log
    .venv/bin/pip install -q akshare >> logs/boot.log 2>&1
}

# ── 2. 保证 state 是 tracking 模式（防假下单指令）─────────────────
.venv/bin/python - <<'PY'
import json, os
p = 'signal_state.json'
d = json.load(open(p, encoding='utf-8')) if os.path.exists(p) else {}
d.setdefault('positions', {})
d.setdefault('realized', 0.0)
d.setdefault('start_equity', 20000.0)
d.setdefault('notified', {})
d.setdefault('baseline_done', True)
d['mode'] = 'tracking'
json.dump(d, open(p, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
PY

# ── 3. 写入完整 crontab（保留原有非 futures 任务）──────────────────
crontab -l 2>/dev/null | grep -v 'futures_signal' > /tmp/ct.futures.base || true
cat >> /tmp/ct.futures.base <<'EOF'
@reboot /bin/bash /home/botuser/futures_signal/bootstrap.sh >> /home/botuser/futures_signal/logs/boot.log 2>&1 # futures-reboot
0 7-23 * * 1-5 cd /home/botuser/futures_signal && .venv/bin/python strategy_top2.py refresh >> logs/refresh.log 2>&1 # futures-refresh
30 8 * * 1-5 cd /home/botuser/futures_signal && .venv/bin/python strategy_top2.py notify am >> logs/auto.log 2>&1 # futures-am
0 13 * * 1-5 cd /home/botuser/futures_signal && .venv/bin/python strategy_top2.py notify noon >> logs/auto.log 2>&1 # futures-noon
30 20 * * 1-5 cd /home/botuser/futures_signal && .venv/bin/python strategy_top2.py notify pm >> logs/auto.log 2>&1 # futures-pm
EOF
crontab /tmp/ct.futures.base

# ── 4. 开机/部署后立即拉一次最新行情 ──────────────────────────────
echo "[$(date)] bootstrap 完成，拉取行情" >> logs/boot.log
.venv/bin/python strategy_top2.py refresh >> logs/boot.log 2>&1
echo "[$(date)] cron:" >> logs/boot.log
crontab -l | grep futures_signal >> logs/boot.log 2>&1
