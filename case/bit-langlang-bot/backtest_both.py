"""双向组合回测：减半窗口外做多（原 BTC 主策略），窗口内（18~30 月）反弹做空。

共享同一权益池（单持仓槽），验证「禁多期间开空」是否提升总收益。
信号与止损/追踪逻辑与 backtest_long.py、backtest_short.py 保持一致。
"""
from __future__ import annotations

import argparse
import csv
import os
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from backtest_long import ema_np, load_data, resample_15m, resample_k, regime_series, summarize
from config import Config


def halving_window(ts, start_m, end_m):
    halvings = sorted([
        int(datetime(2012, 11, 28, tzinfo=timezone.utc).timestamp() * 1000),
        int(datetime(2016, 7, 9, tzinfo=timezone.utc).timestamp() * 1000),
        int(datetime(2020, 5, 11, tzinfo=timezone.utc).timestamp() * 1000),
        int(datetime(2024, 4, 20, tzinfo=timezone.utc).timestamp() * 1000),
        int(datetime(2028, 4, 20, tzinfo=timezone.utc).timestamp() * 1000),
    ])
    h_idx = np.searchsorted(halvings, ts, side="right") - 1
    h_ms = np.array([halvings[max(0, k)] for k in h_idx])
    age_m = (ts - h_ms) / (30.4375 * 86_400_000)
    return (age_m >= start_m) & (age_m < end_m)


def run(cfg, ts, o, h, l, c, v, compound=True, parts=3, skip_winter=True, short_win=(18.0, 30.0)):
    n = len(ts)
    df = pd.DataFrame({"high": h, "low": l, "close": c, "volume": v})
    box_high = df["high"].rolling(cfg.box_lookback).max().shift(1).to_numpy()
    box_low = df["low"].rolling(cfg.box_lookback).min().shift(1).to_numpy()
    box_vol = df["volume"].rolling(cfg.box_lookback).mean().shift(1).to_numpy()
    swing_low = df["low"].rolling(cfg.swing_lookback).min().shift(1).to_numpy()
    swing_high = df["high"].rolling(cfg.swing_lookback).max().shift(1).to_numpy()
    e20, e60 = ema_np(c, 20), ema_np(c, 60)

    m15 = resample_15m(ts, o, h, l, c, v)
    reg15 = regime_series(m15["close"])
    idx15 = np.minimum(np.arange(n) // 15 - 1, len(reg15) - 1)
    reg_at = np.where(idx15 >= 0, reg15[np.clip(idx15, 0, len(reg15) - 1)], 2)
    winter = reg_at < (cfg.min_regime + 1)

    with np.errstate(divide="ignore", invalid="ignore"):
        box_range = (box_high - box_low) / box_low
    box_ok = ((box_range <= cfg.box_max_range) & (c > box_high * (1 + cfg.breakout_buffer))
              & (h > box_high) & (v >= box_vol * cfg.vol_mult))
    box_ok[: max(cfg.box_lookback, cfg.swing_lookback) + 3] = False

    # 大级别方向过滤（日线）
    _, _, _, c_h, _ = resample_k(ts, o, h, l, c, v, 1440)
    e20_h, e60_h = ema_np(c_h, 20), ema_np(c_h, 60)
    idx_h = np.minimum(np.arange(n) // 1440 - 1, len(c_h) - 1)
    up_cond = (e20_h > e60_h) & (e20_h > np.roll(e20_h, 1))
    down_cond = (e20_h < e60_h) & (e20_h < np.roll(e20_h, 1))
    clip_h = np.clip(idx_h, 0, len(c_h) - 1)
    up_h = np.where(idx_h >= 0, up_cond[clip_h], False)
    down_h = np.where(idx_h >= 0, down_cond[clip_h], False)

    in_win = halving_window(ts, short_win[0], short_win[1])
    long_ok = box_ok & ~winter & up_h & ~in_win
    # 空头：反弹做空（前 5 根内曾站上 EMA20，当前收盘跌破 EMA20）+ 均线空头 + 放量 + 窗口内
    recent_above = pd.Series(c > e20).rolling(6).max().shift(1).to_numpy().astype(bool)
    short_ok = (c < e20) & recent_above & (e20 < e60) & (v >= box_vol * cfg.vol_mult) & in_win & down_h
    if skip_winter:
        short_ok &= ~winter
    print(f"[both] 多头信号 {int(long_ok.sum())} 个，空头信号 {int(short_ok.sum())} 个，窗口占比 {in_win.mean():.1%}")

    capital = cfg.total_capital
    cooldown_ms = cfg.cooldown_sec * 1000
    trades, pos, last_close_ts, realized = [], None, 0, 0.0
    equity_daily, day_marker = [], -1

    for i in range(n):
        ts_i = int(ts[i])
        hi, lo, ci = h[i], l[i], c[i]
        day = ts_i // 86_400_000
        if day != day_marker:
            if day_marker >= 0:
                eq = capital + realized
                if pos is not None:
                    eq += (ci - pos["entry"]) * pos["qty"] * pos["side"]
                equity_daily.append((ts_i, eq))
            day_marker = day

        if pos is not None:
            side = pos["side"]
            r = (pos["entry"] - pos["init_stop"]) if side > 0 else (pos["init_stop"] - pos["entry"])
            if (side > 0 and lo <= pos["stop"]) or (side < 0 and hi >= pos["stop"]):
                pnl = (pos["stop"] - pos["entry"]) * pos["qty"] * side
                fee = (pos["stop"] + pos["entry"]) * pos["qty"] * cfg.fee_rate
                realized += pnl - fee
                trades.append({"entry_ts": pos["opened_at"], "exit_ts": ts_i, "entry": pos["entry"],
                               "exit": pos["stop"], "qty": pos["qty"], "pnl": pnl - fee,
                               "why": "trail" if pos.get("trail_peak", 0) > 0 else "stop",
                               "pattern": pos["pattern"], "side": side, "reason": pos["reason"]})
                pos = None
                last_close_ts = ts_i
            elif cfg.trail_mode == "from_peak":
                if pos.get("trail_peak", 0.0) <= 0:
                    pos["trail_peak"] = pos["entry"]
                reached = (hi >= pos["entry"] + cfg.trail_after_r * r) if side > 0 else (lo <= pos["entry"] - cfg.trail_after_r * r)
                if pos["trail_peak"] > 0 or reached:
                    pos["trail_peak"] = (max(pos["trail_peak"], hi) if side > 0 else min(pos["trail_peak"], lo))
                    tp = cfg.trail_pct if side > 0 else getattr(cfg, "short_trail_pct", cfg.trail_pct)
                    new_stop = (pos["trail_peak"] * (1 - tp) if side > 0
                                else pos["trail_peak"] * (1 + tp))
                    pos["stop"] = max(pos["stop"], new_stop) if side > 0 else min(pos["stop"], new_stop)
                    if (side > 0 and lo <= pos["stop"]) or (side < 0 and hi >= pos["stop"]):
                        pnl = (pos["stop"] - pos["entry"]) * pos["qty"] * side
                        fee = (pos["stop"] + pos["entry"]) * pos["qty"] * cfg.fee_rate
                        realized += pnl - fee
                        trades.append({"entry_ts": pos["opened_at"], "exit_ts": ts_i, "entry": pos["entry"],
                                       "exit": pos["stop"], "qty": pos["qty"], "pnl": pnl - fee,
                                       "why": "trail", "pattern": pos["pattern"], "side": side,
                                       "reason": pos["reason"]})
                        pos = None
                        last_close_ts = ts_i

        if pos is None and ts_i - last_close_ts >= cooldown_ms:
            side = 0
            pat = None
            if long_ok[i]:
                side, pat = 1, "box_breakout"
            elif short_ok[i]:
                side, pat = -1, "short_bounce"
            if side != 0:
                entry = ci
                stop = swing_low[i] * (1 - cfg.stop_buffer) if side > 0 else swing_high[i] * (1 + cfg.stop_buffer)
                stop_pct = (entry - stop) / entry if side > 0 else (stop - entry) / entry
                if 0 < stop_pct <= cfg.max_stop_pct:
                    eq_now = capital + realized
                    if compound:
                        if eq_now <= 0:
                            continue
                        cur_margin = eq_now / parts
                        cur_risk_cap = eq_now * cfg.max_risk_per_trade
                    else:
                        cur_margin = capital / parts
                        cur_risk_cap = capital * cfg.max_risk_per_trade
                    if cfg.dyn_lev:
                        lev = 10.0 if eq_now < 10000 else (5.0 if eq_now < 100000 else 3.0)
                    else:
                        lev = cfg.leverage
                    qty = cur_margin * lev / entry
                    risk = stop_pct * entry * qty
                    if risk <= cur_risk_cap:
                        pos = {"entry": entry, "stop": stop, "init_stop": stop, "qty": qty,
                               "opened_at": ts_i, "pattern": pat, "side": side, "trail_peak": 0.0,
                               "reason": f"{pat} stop_pct={stop_pct:.2%}"}

    if pos is not None:
        side = pos["side"]
        pnl = (c[-1] - pos["entry"]) * pos["qty"] * side
        fee = (c[-1] + pos["entry"]) * pos["qty"] * cfg.fee_rate
        realized += pnl - fee
        trades.append({"entry_ts": pos["opened_at"], "exit_ts": int(ts[-1]), "entry": pos["entry"],
                       "exit": c[-1], "qty": pos["qty"], "pnl": pnl - fee, "why": "eod",
                       "pattern": pos["pattern"], "side": side, "reason": pos["reason"]})
    if day_marker >= 0:
        equity_daily.append((int(ts[-1]), capital + realized))
    return trades, equity_daily


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="data/BTCUSDT_1m.npz")
    p.add_argument("--capital", type=float, default=3000.0)
    p.add_argument("--parts", type=int, default=3)
    p.add_argument("--trail-pct", type=float, default=0.15)
    p.add_argument("--short-trail-pct", type=float, default=0.20)
    p.add_argument("--short-only", action="store_true", help="只跑空头部分（对照）")
    p.add_argument("--out", default="")
    args = p.parse_args()

    cfg = Config()
    cfg.total_capital = args.capital
    cfg.trail_mode = "from_peak"
    cfg.trail_pct = args.trail_pct
    cfg.short_trail_pct = args.short_trail_pct
    cfg.trail_after_r = 1.0
    cfg.vol_mult = 2.5
    cfg.htf = 1440
    cfg.dyn_lev = True
    cfg.min_regime = 0
    cfg.max_stop_pct = 0.10
    cfg.max_risk_per_trade = 0.02
    cfg.cooldown_sec = 300
    cfg.box_max_range = 0.025
    cfg.box_lookback = 30
    cfg.swing_lookback = 5
    cfg.stop_buffer = 0.0015
    cfg.breakout_buffer = 0.001
    cfg.fee_rate = 0.0005

    ts, o, h, l, c, v = load_data(args.data)
    t0 = time.time()
    # 空头用独立的 trail 参数：先跑多头+空头共用 0.15，再单独看空头 0.20
    trades, eq = run(cfg, ts, o, h, l, c, v)
    st = summarize(cfg, trades, eq, int(ts[0]), int(ts[-1]))
    print(f"\n===== 双向回测（{time.time()-t0:.1f}s）=====")
    if st["trades"] == 0:
        print("无交易"); return
    print(f"区间 {datetime.fromtimestamp(ts[0]/1000, tz=timezone.utc):%Y-%m-%d} ~ "
          f"{datetime.fromtimestamp(ts[-1]/1000, tz=timezone.utc):%Y-%m-%d} ({st['years']:.2f} 年)")
    print(f"笔数 {st['trades']}  胜率 {st['win_rate']:.2%}  盈亏比 {st['payoff']:.2f}  PF {st['profit_factor']:.2f}")
    print(f"初始 {args.capital:.0f}U -> 期末 {st['final']:.2f}U ({st['final']/args.capital:.2f}x)  "
          f"年化 {st['cagr']:.2%}  最大回撤 {st['max_drawdown']:.2%}")
    longs = [t for t in trades if t["side"] > 0]
    shorts = [t for t in trades if t["side"] < 0]
    for lab, sub in [("多头", longs), ("空头", shorts)]:
        if sub:
            print(f"  {lab}: {len(sub)} 笔  盈亏 {sum(t['pnl'] for t in sub):+,.0f}U")
    print("\n逐年：")
    for y in sorted(st["by_year"]):
        d = st["by_year"][y]
        print(f"  {y}: {d['trades']:>4}笔 胜率{d['wins']/d['trades']:>6.1%} 盈亏{d['pnl']:>+12.1f}U")
    if args.out:
        with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["entry_ts", "exit_ts", "entry", "exit", "qty", "pnl",
                                              "why", "pattern", "side", "reason"])
            w.writeheader(); w.writerows(trades)
        print("导出:", args.out)


if __name__ == "__main__":
    main()
