"""BTC 做空策略回测（bit浪浪 空单贡献 130.9 万 U / 胜率 39.2%，我们此前完全没做空）。

信号：大级别空头趋势（HTF EMA20<EMA60 且向下）+ 1m 向下箱体突破 + 放量
止损：最近 N 根 1m 高点上方；止盈：达到 1R 后从最低价反弹 trail_pct 平仓
"""
from __future__ import annotations

import argparse
import csv
import os
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from backtest_long import (ema_np, load_data, resample_15m, resample_k,
                           regime_series, summarize)


def precompute(cfg, ts, o, h, l, c, v, resample):
    n = len(ts)
    df = pd.DataFrame({"high": h, "low": l, "close": c, "volume": v})
    box_high = df["high"].rolling(cfg.box_lookback).max().shift(1).to_numpy()
    box_low = df["low"].rolling(cfg.box_lookback).min().shift(1).to_numpy()
    box_vol = df["volume"].rolling(cfg.box_lookback).mean().shift(1).to_numpy()
    swing_high = df["high"].rolling(cfg.swing_lookback).max().shift(1).to_numpy()
    e20 = ema_np(c, 20)
    e60 = ema_np(c, 60)

    trend_k = max(1, 15 // resample)
    if trend_k == 15:
        m15 = resample_15m(ts, o, h, l, c, v)
    else:
        ts_t, h_t, l_t, c_t, v_t = resample_k(ts, o, h, l, c, v, trend_k)
        m15 = {"ts": ts_t, "high": h_t, "low": l_t, "close": c_t, "volume": v_t}
    reg15 = regime_series(m15["close"])
    idx15 = np.minimum(np.arange(n) // trend_k - 1, len(reg15) - 1)
    reg15_at = np.where(idx15 >= 0, reg15[np.clip(idx15, 0, len(reg15) - 1)], 2)
    early_n = 60 * trend_k
    reg_at = reg15_at.copy()
    if n > 60:
        reg_at[:early_n] = regime_series(c[:early_n])
    winter = reg_at < (cfg.min_regime + 1)

    with np.errstate(divide="ignore", invalid="ignore"):
        box_range = (box_high - box_low) / box_low
    # 空头：向下突破箱体下沿 + 放量 + 均线空头排列
    if getattr(cfg, "short_signal", "breakdown") == "bounce":
        # 反弹做空：前 5 根内曾站上 EMA20，当前收盘跌回 EMA20 下方（反弹结束）
        recent_above = pd.Series(c > e20).rolling(6).max().shift(1).to_numpy().astype(bool)
        short_ok = (c < e20) & recent_above & (e20 < e60) & (v >= box_vol * cfg.vol_mult)
    else:
        short_ok = (
            (box_range <= cfg.box_max_range)
            & (c < box_low * (1 - cfg.breakout_buffer))
            & (l < box_low)
            & (v >= box_vol * cfg.vol_mult)
            & (e20 < e60)
        )
    short_ok[: max(cfg.box_lookback, cfg.swing_lookback) + 3] = False
    if cfg.short_skip_winter:
        short_ok &= ~winter   # 冬季（弱势）不开空，与多头同理

    if cfg.halving_short:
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
        in_win = (age_m >= cfg.halving_skip_start) & (age_m < cfg.halving_skip_end)
        short_ok &= in_win
        print(f"[short] 仅在减半后 {cfg.halving_skip_start}~{cfg.halving_skip_end} 月做空：窗口占比 {in_win.mean():.1%}")

    if cfg.htf > 0:
        htf_bars = max(1, cfg.htf // resample)
        _, _, _, c_h, _ = resample_k(ts, o, h, l, c, v, htf_bars)
        e20_h = ema_np(c_h, 20)
        e60_h = ema_np(c_h, 60)
        down = (e20_h < e60_h) & (e20_h < np.roll(e20_h, 1))
        idx_h = np.minimum(np.arange(n) // htf_bars - 1, len(c_h) - 1)
        htf_ok = np.where(idx_h >= 0, down[np.clip(idx_h, 0, len(c_h) - 1)], False)
        short_ok &= htf_ok
        print(f"[short] 大级别空头过滤 HTF={cfg.htf}min，允许开仓占比 {htf_ok.mean():.1%}")
    print(f"[short] 预计算完成：空头信号 {int(short_ok.sum())} 个")
    return short_ok, swing_high


def run_short(cfg, ts, o, h, l, c, v, parts, compound, resample):
    n = len(ts)
    short_ok, swing_high = precompute(cfg, ts, o, h, l, c, v, resample)

    capital = cfg.total_capital
    margin0 = cfg.position_size if cfg.position_size > 0 else capital / parts
    risk_cap0 = capital * cfg.max_risk_per_trade
    cooldown_ms = cfg.cooldown_sec * 1000
    trades = []
    pos = None
    last_close_ts = 0
    realized = 0.0
    equity_daily = []
    day_marker = -1

    for i in range(n):
        ts_i = int(ts[i])
        hi, lo, ci = h[i], l[i], c[i]
        day = ts_i // 86_400_000
        if day != day_marker:
            if day_marker >= 0:
                eq = capital + realized + ((pos["entry"] - ci) * pos["qty"] if pos else 0.0)
                equity_daily.append((ts_i, eq))
            day_marker = day

        if pos is not None:
            r = pos["stop"] - pos["entry"]      # 空单的初始风险 R（向上）
            if hi >= pos["stop"]:
                pnl = (pos["entry"] - pos["stop"]) * pos["qty"]
                fee = (pos["stop"] + pos["entry"]) * pos["qty"] * cfg.fee_rate
                realized += pnl - fee
                trades.append({"entry_ts": pos["opened_at"], "exit_ts": ts_i, "entry": pos["entry"],
                               "exit": pos["stop"], "qty": pos["qty"], "pnl": pnl - fee,
                               "why": "trail" if pos.get("trail_peak", 0) > 0 else "stop",
                               "pattern": "short_breakdown", "reason": pos["reason"]})
                pos = None
                last_close_ts = ts_i
            elif cfg.trail_mode == "from_peak":
                if pos.get("trail_peak", 0.0) <= 0:
                    pos["trail_peak"] = pos["entry"]
                if pos["trail_peak"] > 0 or lo <= pos["entry"] - cfg.trail_after_r * r:
                    pos["trail_peak"] = min(pos["trail_peak"], lo)
                    new_stop = pos["trail_peak"] * (1 + cfg.trail_pct)
                    if new_stop < pos["stop"]:
                        pos["stop"] = new_stop
                    if hi >= pos["stop"]:
                        pnl = (pos["entry"] - pos["stop"]) * pos["qty"]
                        fee = (pos["stop"] + pos["entry"]) * pos["qty"] * cfg.fee_rate
                        realized += pnl - fee
                        trades.append({"entry_ts": pos["opened_at"], "exit_ts": ts_i, "entry": pos["entry"],
                                       "exit": pos["stop"], "qty": pos["qty"], "pnl": pnl - fee,
                                       "why": "trail", "pattern": "short_breakdown", "reason": pos["reason"]})
                        pos = None
                        last_close_ts = ts_i

        if pos is None and ts_i - last_close_ts >= cooldown_ms and short_ok[i]:
            entry = ci
            stop = swing_high[i] * (1 + cfg.stop_buffer)
            if stop > 0 and stop > entry:
                stop_pct = (stop - entry) / entry
                if compound:
                    eq_now = capital + realized
                    if eq_now <= 0:
                        continue
                    cur_margin = eq_now / parts
                    cur_risk_cap = eq_now * cfg.max_risk_per_trade
                else:
                    cur_margin = margin0
                    cur_risk_cap = risk_cap0
                if cfg.dyn_lev:
                    eq_now = capital + realized
                    lev = 10.0 if eq_now < 10000 else (5.0 if eq_now < 100000 else 3.0)
                else:
                    lev = cfg.leverage
                qty = cur_margin * lev / entry
                risk = (stop - entry) * qty
                if 0 < stop_pct <= cfg.max_stop_pct and risk <= cur_risk_cap:
                    pos = {"entry": entry, "stop": stop, "init_stop": stop, "qty": qty,
                           "opened_at": ts_i, "pattern": "short_breakdown", "trail_peak": 0.0,
                           "reason": f"short_breakdown stop_pct={stop_pct:.2%}"}

    if pos is not None:
        pnl = (pos["entry"] - c[-1]) * pos["qty"]
        fee = (c[-1] + pos["entry"]) * pos["qty"] * cfg.fee_rate
        realized += pnl - fee
        trades.append({"entry_ts": pos["opened_at"], "exit_ts": int(ts[-1]), "entry": pos["entry"],
                       "exit": c[-1], "qty": pos["qty"], "pnl": pnl - fee, "why": "eod",
                       "pattern": "short_breakdown", "reason": pos["reason"]})
        pos = None
    if day_marker >= 0:
        equity_daily.append((int(ts[-1]), capital + realized))
    return trades, equity_daily


def main():
    p = argparse.ArgumentParser(description="BTC 做空策略回测")
    p.add_argument("--data", default="data/BTCUSDT_1m.npz")
    p.add_argument("--capital", type=float, default=3000.0)
    p.add_argument("--parts", type=int, default=3)
    p.add_argument("--leverage", type=float, default=5.0)
    p.add_argument("--htf", type=int, default=1440)
    p.add_argument("--trail-pct", type=float, default=0.15)
    p.add_argument("--trail-after-r", type=float, default=1.0)
    p.add_argument("--vol-mult", type=float, default=2.5)
    p.add_argument("--stop-buffer", type=float, default=0.0015)
    p.add_argument("--min-regime", type=int, default=0)
    p.add_argument("--max-stop-pct", type=float, default=0.10)
    p.add_argument("--max-risk-per-trade", type=float, default=0.02)
    p.add_argument("--cooldown-sec", type=int, default=300)
    p.add_argument("--position-size", type=float, default=0.0)
    p.add_argument("--resample", type=int, default=1)
    p.add_argument("--out", default="")
    p.add_argument("--halving-short", action="store_true", help="仅在减半后屏蔽窗口内做空")
    p.add_argument("--halving-start", type=float, default=18.0)
    p.add_argument("--halving-end", type=float, default=30.0)
    p.add_argument("--short-skip-winter", type=int, default=1, help="1=冬季不做空（原逻辑）；0=冬季也做空")
    p.add_argument("--signal", default="breakdown", choices=["breakdown", "bounce"],
                   help="breakdown=向下突破追空；bounce=反弹到EMA20受阻后做空")
    args = p.parse_args()

    from config import Config
    cfg = Config()
    cfg.total_capital = args.capital
    cfg.htf = args.htf
    cfg.trail_mode = "from_peak"
    cfg.trail_pct = args.trail_pct
    cfg.trail_after_r = args.trail_after_r
    cfg.vol_mult = args.vol_mult
    cfg.stop_buffer = args.stop_buffer
    cfg.min_regime = args.min_regime
    cfg.max_stop_pct = args.max_stop_pct
    cfg.max_risk_per_trade = args.max_risk_per_trade
    cfg.cooldown_sec = args.cooldown_sec
    cfg.position_size = args.position_size
    cfg.halving_short = args.halving_short
    cfg.halving_skip_start = args.halving_start
    cfg.halving_skip_end = args.halving_end
    cfg.short_skip_winter = bool(args.short_skip_winter)
    cfg.short_signal = args.signal

    ts, o, h, l, c, v = load_data(args.data)
    t0 = time.time()
    trades, eq = run_short(cfg, ts, o, h, l, c, v, args.parts, True, args.resample)
    st = summarize(cfg, trades, eq, int(ts[0]), int(ts[-1]))
    print(f"\n===== 做空回测（{time.time()-t0:.1f}s）=====")
    if st["trades"] == 0:
        print("没有产生任何交易")
        return
    print(f"区间: {datetime.fromtimestamp(ts[0]/1000, tz=timezone.utc):%Y-%m-%d} ~ "
          f"{datetime.fromtimestamp(ts[-1]/1000, tz=timezone.utc):%Y-%m-%d} ({st['years']:.2f} 年)")
    print(f"交易笔数: {st['trades']}  胜率: {st['win_rate']:.2%}  盈亏比: {st['payoff']:.2f}  利润因子: {st['profit_factor']:.2f}")
    print(f"初始 {args.capital:.0f}U -> 期末 {st['final']:.2f}U ({st['final']/args.capital:.2f}x)  年化 {st['cagr']:.2%}  最大回撤 {st['max_drawdown']:.2%}")
    print("\n逐年：")
    for y in sorted(st["by_year"]):
        d = st["by_year"][y]
        print(f"  {y}: {d['trades']:>4}笔 胜率{d['wins']/d['trades']:>6.1%} 盈亏{d['pnl']:>+12.1f}U")
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["entry_ts", "exit_ts", "entry", "exit", "qty",
                                              "pnl", "why", "pattern", "reason"])
            w.writeheader()
            w.writerows(trades)
        print(f"\n导出: {args.out}")


if __name__ == "__main__":
    main()
