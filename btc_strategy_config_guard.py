#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BTC 日线策略 · 配置防快照回滚自愈（由 /home/botuser/auto_update_all.sh 每日 07:30 调用）

用法: python3 btc_strategy_config_guard.py <live_config> <repo_template_config>

原则:
  1. 期望参数从 GitHub 主网空模板读取（单一权威来源），enabled/auto_live 固定 True
  2. 只改白名单字段，绝不触碰本机专属: api_key / api_secret / 邮箱 / 代理 / 其他自定义字段
  3. 若主网密钥为空或 JSON 损坏，停下不动文件，写告警退出
  4. 修复前先备份到 /home/botuser/.btc_config_guard_backups/（不在 /opt 下，避免被快照回滚）
"""
import hashlib
import json
import os
import sys
import datetime

LIVE = sys.argv[1] if len(sys.argv) > 1 else "/opt/btc_strategy/monitor_config.json"
TPL = sys.argv[2] if len(sys.argv) > 2 else ""
BACKUP_DIR = "/home/botuser/.btc_config_guard_backups"

# 从模板同步的白名单字段（section, key）
SYNC_KEYS = [
    ("binance", "leverage"),
    ("binance", "use_testnet"),
    ("binance", "auto_stop_order"),
    ("strategy", "vt"),
    ("strategy", "exposure_cap"),
    ("strategy", "atr_n"),
    ("strategy", "halving_long_blackout_start"),
    ("strategy", "halving_long_blackout_end"),
    ("strategy", "bear_bottom_start_month"),
    ("strategy", "bear_bottom_dd"),
    ("strategy", "long_stop"),
]
# 本机实盘固定开启的开关（模板为安全默认 false，不照抄）
FORCE_TRUE = [("binance", "enabled"), ("binance", "auto_live")]


def key_sha8(cfg):
    return hashlib.sha256((cfg.get("binance", {}).get("api_key") or "").encode()).hexdigest()[:8]


def main():
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(LIVE, encoding="utf-8") as f:
            live = json.load(f)
    except Exception as e:
        print("[%s] [config_guard] ✘ 读取实盘配置失败: %s，不动文件" % (ts, e))
        return 1

    b = live.get("binance", {})
    if not (b.get("api_key") or "").strip() or not (b.get("api_secret") or "").strip():
        print("[%s] [config_guard] ✘ 主网密钥为空，禁止自愈，请人工检查" % ts)
        return 1

    expected = {}
    if TPL and os.path.isfile(TPL):
        try:
            with open(TPL, encoding="utf-8") as f:
                tpl = json.load(f)
            for sec, key in SYNC_KEYS:
                if key in tpl.get(sec, {}):
                    expected[(sec, key)] = tpl[sec][key]
        except Exception as e:
            print("[%s] [config_guard] ⚠ 模板读取失败(%s)，仅校核固定开关" % (ts, e))
    for sec, key in FORCE_TRUE:
        expected[(sec, key)] = True

    sha_before = key_sha8(live)
    changes = []
    for (sec, key), want in expected.items():
        cur = live.setdefault(sec, {}).get(key)
        if cur != want:
            changes.append("%s.%s: %r -> %r" % (sec, key, cur, want))
            live[sec][key] = want

    if not changes:
        print("[%s] [config_guard] 配置校验通过，无需自愈（key_sha8=%s）" % (ts, sha_before))
        return 0

    # 校验写回后密钥不变
    assert key_sha8(live) == sha_before, "密钥哈希异常，拒绝写入"

    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = os.path.join(BACKUP_DIR, "monitor_config_pre_guard_%s.json" % stamp)
    with open(LIVE, "rb") as f:
        raw = f.read()
    with open(bak, "wb") as f:
        f.write(raw)

    with open(LIVE, "w", encoding="utf-8") as f:
        f.write(json.dumps(live, ensure_ascii=False, indent=2) + "\n")

    print("[%s] [config_guard] ⚠ 检测到配置与模板不一致（疑似快照回滚），已自愈 %d 项:" % (ts, len(changes)))
    for c in changes:
        print("[%s] [config_guard]   %s" % (ts, c))
    print("[%s] [config_guard] 主网密钥未动（key_sha8=%s）；修复前备份 %s" % (ts, sha_before, bak))
    return 0


if __name__ == "__main__":
    sys.exit(main())
