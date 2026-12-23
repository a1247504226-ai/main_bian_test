#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主网真实下单常驻调度器（仅信号变更才下单 · 完全对齐回测口径）

回测 2410× 的完整风控（8×ATR 止损、60h 冷却、趋势失效离场、次根开盘成交）
都在 live_monitor.step() 状态机里，已由 verify.py 验证与回测引擎逐点一致。
本调度器每轮调用 trade.py sync_state：**仅当 step() 产生信号变更事件
（ENTER/STOP/TREND）时才动真实仓**；无事件时只推进状态机，不查仓/不补仓/不撤单，
因此用户手动平仓后不会被自动补回。有事件时名义 = 真实可用余额 × 杠杆 × 0.97
（2x 满仓滚仓，随真实盈亏复利），并挂 8×ATR STOP_MARKET 止损单。

防错全部复用：行情新鲜度 / 冷却 / STOP.flag / 并发锁 / 整数杠杆 / 主网告警 /
成交复核 / 挂止损失败回滚 / 共享权重账本（与两 bot、周报、自动更新脚本合力限速）。

key 只从 exchange.key_file 指向的受保护文件读，不进 config / git。

用法：
  python3 run_live.py --once     # 单轮
  python3 run_live.py --loop     # 常驻循环（默认 60 秒）
  python3 run_live.py --status   # 只读状态，不动作
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
import time

import live_monitor as L

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "autotrade_state.json")
LOG = os.path.join(HERE, "run_live.log")
CST = datetime.timezone(datetime.timedelta(hours=8))


def log(msg):
    line = f"[{datetime.datetime.now(CST):%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(s):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def check_mainnet_guard(cfg):
    """启动前强校验：必须主网 + 允许主网 + enabled，否则拒绝启动。"""
    e = cfg.get("exchange") or {}
    if not e.get("key_file"):
        sys.exit("[拒绝] exchange.key_file 未配置（主网 key 必须来自受保护文件）")
    try:
        from trade import cfg_bool, load_key_file
        kv = load_key_file(e["key_file"])
        if not kv.get("BINANCE_API_KEY") or not kv.get("BINANCE_API_SECRET"):
            sys.exit("[拒绝] key_file 里没有 BINANCE_API_KEY / BINANCE_API_SECRET")
    except SystemExit:
        raise
    except Exception as err:
        sys.exit(f"[拒绝] 无法读取 key_file：{err}")
    if cfg_bool(e.get("testnet"), default=True, name="exchange.testnet"):
        sys.exit("[拒绝] exchange.testnet=true，本调度器只用于主网真实下单")
    if not cfg_bool(e.get("allow_mainnet"), default=False, name="exchange.allow_mainnet"):
        sys.exit("[拒绝] exchange.allow_mainnet 必须为 true")
    if not cfg_bool(e.get("enabled"), default=False, name="exchange.enabled"):
        sys.exit("[拒绝] exchange.enabled 必须为 true")


def run_once(cfg):
    """每轮调用 trade.py sync_state：状态机推进 + 持仓/止损单对齐。
    [坑61] STOP.flag 只拦开新仓（在 sync_state 内部判定），平仓 / 止损单校对必须放行——
    否则放 STOP.flag 停机后，若状态机要求离场或止损，反而卡死平不了仓。
    因此这里不再提前 return，照常调 sync_state，由它按 STOP.flag 精细放行。
    """
    if os.path.exists(os.path.join(HERE, "STOP.flag")):
        log("[STOP.flag] 本机已停用开新仓，仍执行 sync_state 以放行平仓/止损校对")
    rc = subprocess.call([sys.executable, os.path.join(HERE, "trade.py"), "sync_state"],
                         cwd=HERE)
    st = load_state()
    st["last_sync"] = int(time.time())
    st["last_sync_rc"] = rc
    save_state(st)
    if rc != 0:
        log(f"trade.py sync_state 返回码 {rc}（详见 trade.log）")


def run_status(cfg):
    state = load_state()
    snap = L.snapshot(cfg)
    s = L.load_state()
    print(f"主网行情    {snap['price']:,.2f}")
    print(f"4h EMA50/200 {snap['ema_fast']:,.0f} / {snap['ema_slow']:,.0f}")
    print(f"当前 want   {snap['want']}")
    print(f"状态机 mode {s.get('mode', 'flat')}  stop={float(s.get('stop_price') or 0):,.2f}")
    cd = int(s.get("cooldown_until", 0) or 0)
    print(f"冷却        还剩 {(cd - int(time.time()*1000))/3600000:.1f} 小时"
          if cd > int(time.time() * 1000) else "冷却 无")
    print(f"纸上权益    {float(s.get('equity') or 0):,.2f} USDT")
    print(f"STOP.flag   {'存在（已停用）' if os.path.exists(os.path.join(HERE, 'STOP.flag')) else '无'}")
    print(f"上次 sync   {state.get('last_sync') or '从未触发'} (rc={state.get('last_sync_rc')})")


def main():
    ap = argparse.ArgumentParser(description="BTC 2X 主网真实下单常驻调度器（仅信号变更才下单·回测口径）")
    ap.add_argument("--once", action="store_true", help="单轮")
    ap.add_argument("--loop", action="store_true", help="常驻循环")
    ap.add_argument("--interval", type=int, default=60, help="探测间隔秒，默认 60")
    ap.add_argument("--status", action="store_true", help="只读状态，不动作")
    args = ap.parse_args()

    cfg = L.load_cfg()
    check_mainnet_guard(cfg)

    if args.status:
        run_status(cfg)
        return 0

    banner = "[主网真实下单·仅信号变更] ⚠⚠⚠ 8ATR止损+60h冷却+2x满仓滚仓，仅ENTER/STOP/TREND事件下单 ⚠⚠⚠"
    log(banner)
    if args.once:
        run_once(cfg)
        return 0

    log(f"进入常驻循环（探测间隔 {args.interval}s）")
    while True:
        try:
            run_once(cfg)
        except Exception as ex:                  # noqa: BLE001
            log(f"本轮异常：{type(ex).__name__}: {ex}")
        time.sleep(max(30, args.interval))


if __name__ == "__main__":
    sys.exit(main())
