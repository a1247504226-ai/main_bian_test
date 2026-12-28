"""长周期回测：用与 strategy.py 完全一致的信号逻辑，在多年 1m K 线上回放。

性能：信号条件全部向量化预计算（numpy/pandas rolling），主循环只做持仓管理与稀疏信号判断，
470 万根 1m K 线约 1-2 分钟跑完。

用法：
  python backtest_long.py --data data/BTCUSDT_1m.npz --out data/bt_9y.csv
  python backtest_long.py --data data/BTCUSDT_1m.npz --patterns box_breakout
"""
from __future__ import annotations

import argparse
import csv
import os
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from config import Config


def ema_np(x: np.ndarray, period: int) -> np.ndarray:
    """与 strategy._ema 完全一致的 EMA（初始值 = 第一个值）。"""
    k = 2.0 / (period + 1)
    out = np.empty_like(x, dtype=np.float64)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = x[i] * k + out[i - 1] * (1 - k)
    return out


def resample_k(ts: np.ndarray, o: np.ndarray, h: np.ndarray, l: np.ndarray,
               c: np.ndarray, v: np.ndarray, k: int) -> tuple:
    """按数组位置每 k 根聚合为一根（与 backtest.py 的 resample 一致）。"""
    n = len(ts) // k
    ts_k = ts[: n * k].reshape(n, k)[:, 0]
    h_k = h[: n * k].reshape(n, k).max(axis=1)
    l_k = l[: n * k].reshape(n, k).min(axis=1)
    c_k = c[: n * k].reshape(n, k)[:, -1]
    v_k = v[: n * k].reshape(n, k).sum(axis=1)
    return ts_k, h_k, l_k, c_k, v_k


def resample_15m(ts: np.ndarray, o: np.ndarray, h: np.ndarray, l: np.ndarray,
                 c: np.ndarray, v: np.ndarray) -> Dict[str, np.ndarray]:
    """按数组位置每 15 根 1m 聚合为一根 15m（与 backtest.py 的 resample 一致）。"""
    ts15, h15, l15, c15, v15 = resample_k(ts, o, h, l, c, v, 15)
    return {"ts": ts15, "high": h15, "low": l15, "close": c15, "volume": v15}


def regime_series(closes: np.ndarray) -> np.ndarray:
    """对每个位置返回 0=winter 1=autumn 2=spring 3=summer（与 market_regime 同规则）。

    长度不足 60 时与 market_regime 一致返回 spring(2)。
    """
    e20 = ema_np(closes, 20)
    e60 = ema_np(closes, 60)
    n = len(closes)
    out = np.full(n, 2, dtype=np.int8)
    for i in range(60, n):
        if e20[i] > e60[i] and e20[i] > e20[i - 5]:
            out[i] = 3
        elif e20[i] > e60[i]:
            out[i] = 2
        elif e20[i] > e60[i] * 0.995:
            out[i] = 1
        else:
            out[i] = 0
    return out


def load_data(path: str):
    with np.load(path) as z:
        ts = z["ts"].astype(np.int64)
        o = z["open"].astype(np.float64)
        h = z["high"].astype(np.float64)
        l = z["low"].astype(np.float64)
        c = z["close"].astype(np.float64)
        v = z["volume"].astype(np.float64)
    # 去掉重复/乱序时间戳，保证严格递增
    if len(ts) > 1:
        keep = np.concatenate([[True], np.diff(ts) > 0])
        ts, o, h, l, c, v = ts[keep], o[keep], h[keep], l[keep], c[keep], v[keep]
    return ts, o, h, l, c, v


def run_backtest(cfg: Config, ts, o, h, l, c, v, compound: bool = False, resample: int = 1, parts: int = 3):
    if parts < 1:
        parts = 1
    if resample > 1:
        ts, h, l, c, v = resample_k(ts, o, h, l, c, v, resample)
        o = c  # 聚合后开盘价不再使用
    n = len(ts)
    trend_k = max(1, 15 // resample)  # 趋势周期固定 15 分钟：1m 信号=15 根，5m 信号=3 根，15m 信号=1 根
    print(f"[long] 数据 {n} 根，{datetime.fromtimestamp(ts[0]/1000, tz=timezone.utc):%Y-%m-%d} "
          f"~ {datetime.fromtimestamp(ts[-1]/1000, tz=timezone.utc):%Y-%m-%d}")

    df = pd.DataFrame({"high": h, "low": l, "close": c, "volume": v})

    # ---- 向量化预计算（与 strategy.py 的切片口径对齐：rolling(k).max().shift(1) 在 i 处 = max(x[i-k:i])）----
    box_high = df["high"].rolling(cfg.box_lookback).max().shift(1).to_numpy()
    box_low = df["low"].rolling(cfg.box_lookback).min().shift(1).to_numpy()
    box_vol = df["volume"].rolling(cfg.box_lookback).mean().shift(1).to_numpy()
    swing_low = df["low"].rolling(cfg.swing_lookback).min().shift(1).to_numpy()
    high_n = df["high"].rolling(cfg.momo_lookback).max().shift(1).to_numpy()
    vol_n = df["volume"].rolling(cfg.momo_lookback).mean().shift(1).to_numpy()

    e20 = ema_np(c, 20)
    e60 = ema_np(c, 60)

    # 15m 趋势 → 映射回信号周期：第 i 根使用已完成的趋势 K 线（index = i//trend_k - 1）
    if trend_k == 15:
        m15 = resample_15m(ts, o, h, l, c, v)
    else:
        ts_t, h_t, l_t, c_t, v_t = resample_k(ts, o, h, l, c, v, trend_k)
        m15 = {"ts": ts_t, "high": h_t, "low": l_t, "close": c_t, "volume": v_t}
    reg15 = regime_series(m15["close"])
    idx15 = np.minimum(np.arange(n) // trend_k - 1, len(reg15) - 1)
    reg15_at = np.where(idx15 >= 0, reg15[np.clip(idx15, 0, len(reg15) - 1)], 2)
    # 早期趋势 K 线还没攒够 60 根时，与 strategy.detect_signal 一致：退回用信号周期 closes 判断
    early_n = 60 * trend_k
    reg_at = reg15_at.copy()
    if n > 60:
        reg_at[:early_n] = regime_series(c[:early_n])
    # min_regime: 0=非冬季 1=春夏 2=仅夏季
    active = reg_at >= (cfg.min_regime + 1)
    winter = ~active

    # ---- 形态一：箱体突破 ----
    with np.errstate(divide="ignore", invalid="ignore"):
        box_range = (box_high - box_low) / box_low
    box_ok = (
        (box_range <= cfg.box_max_range)
        & (c > box_high * (1 + cfg.breakout_buffer))
        & (h > box_high)
        & (v >= box_vol * cfg.vol_mult)
    )
    box_ok[: max(cfg.box_lookback, cfg.momo_lookback) + cfg.swing_lookback + 3] = False

    # ---- 形态二：主升浪启动 ----
    with np.errstate(divide="ignore", invalid="ignore"):
        base = np.roll(c, cfg.momo_lookback)          # closes[-n-1] = close[i-n]
        gain_n = (c - base) / base
        ext = (c - e20) / e20
    mom_ok = (
        (e20 > e60)
        & (e20 > np.roll(e20, 3))
        & (c > high_n * (1 + cfg.breakout_buffer))
        & (gain_n >= cfg.momo_min_gain)
        & (v >= vol_n * cfg.vol_mult)
        & (ext <= cfg.momo_max_extension)
    )
    mom_ok[:70] = False

    # 冬季过滤
    box_ok &= ~winter
    mom_ok &= ~winter

    # 大级别过滤（4h / 日线）：大级别 EMA20 在 EMA60 上方且向上才允许开仓
    htf_ok = np.ones(n, dtype=bool)
    if cfg.htf > 0:
        htf_bars = max(1, cfg.htf // resample)
        _, _, _, c_h, _ = resample_k(ts, o, h, l, c, v, htf_bars)
        e20_h = ema_np(c_h, 20)
        e60_h = ema_np(c_h, 60)
        up = (e20_h > e60_h) & (e20_h > np.roll(e20_h, 1))
        idx_h = np.minimum(np.arange(n) // htf_bars - 1, len(c_h) - 1)
        htf_ok = np.where(idx_h >= 0, up[np.clip(idx_h, 0, len(c_h) - 1)], False)
        box_ok &= htf_ok
        mom_ok &= htf_ok
        print(f"[long] 大级别过滤 HTF={cfg.htf}min，允许开仓占比 {htf_ok.mean():.1%}")

    # ---- 牛熊周期过滤（事前可观测，挡掉熊市反弹）----
    _, _, _, c_d, _ = resample_k(ts, o, h, l, c, v, 1440)
    ma200_d = pd.Series(c_d).rolling(200).mean().to_numpy()
    hi365_d = pd.Series(c_d).rolling(365).max().to_numpy()
    idx_d = np.clip(np.minimum(np.arange(n) // 1440 - 1, len(c_d) - 1), 0, len(c_d) - 1)
    ma200_at = np.where(np.arange(n) // 1440 - 1 >= 0, ma200_d[idx_d], np.nan)
    hi365_at = np.where(np.arange(n) // 1440 - 1 >= 0, hi365_d[idx_d], np.nan)
    if cfg.cycle_filter != "off" or cfg.cycle_dd_max > 0:
        macro_ok = np.ones(n, dtype=bool)
        if cfg.cycle_filter in ("ma200", "both"):
            macro_ok &= np.where(np.isnan(ma200_at), True, c > ma200_at)
        if cfg.cycle_filter in ("weekly", "both"):
            _, _, _, c_w, _ = resample_k(ts, o, h, l, c, v, 10080)
            we20, we60 = ema_np(c_w, 20), ema_np(c_w, 60)
            idx_w = np.clip(np.minimum(np.arange(n) // 10080 - 1, len(c_w) - 1), 0, len(c_w) - 1)
            w20_at = np.where(np.arange(n) // 10080 - 1 >= 0, we20[idx_w], np.nan)
            w60_at = np.where(np.arange(n) // 10080 - 1 >= 0, we60[idx_w], np.nan)
            macro_ok &= np.where(np.isnan(w20_at) | np.isnan(w60_at), True, w20_at > w60_at)
        if cfg.cycle_dd_max > 0:
            dd_at = c / hi365_at - 1
            macro_ok &= np.where(np.isnan(dd_at), True, dd_at >= -cfg.cycle_dd_max)
        box_ok &= macro_ok
        mom_ok &= macro_ok
        print(f"[long] 牛熊周期过滤 {cfg.cycle_filter} dd<={cfg.cycle_dd_max}：允许开仓占比 {macro_ok.mean():.1%}")

    # ---- BTC 四年减半周期屏蔽（外生日历，事前可观测）----
    if cfg.halving_skip:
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
        skip = (age_m >= cfg.halving_skip_start) & (age_m < cfg.halving_skip_end)
        box_ok &= ~skip
        mom_ok &= ~skip
        print(f"[long] 减半周期屏蔽 {cfg.halving_skip_start}~{cfg.halving_skip_end} 月：屏蔽占比 {skip.mean():.1%}")

    patterns = [p.strip() for p in cfg.patterns.split(",") if p.strip()]
    order = [p for p in patterns if p in ("box_breakout", "momentum_launch", "pullback")]

    # ---- 形态三：大级别回踩（1m 看着像追高，切到日线才发现是回踩）----
    pullback_ok = np.zeros(n, dtype=bool)
    if "pullback" in order:
        ts_d, h_d, l_d, c_d, v_d = resample_k(ts, o, h, l, c, v, 1440)
        e20_d = ema_np(c_d, cfg.pullback_ema)
        low3_d = pd.Series(l_d).rolling(3).min().shift(1).to_numpy()
        idx_d = np.minimum(np.arange(n) // 1440 - 1, len(c_d) - 1)
        clip_d = np.clip(idx_d, 0, len(c_d) - 1)
        e20_at = np.where(idx_d >= 0, e20_d[clip_d], np.nan)
        low3_at = np.where(idx_d >= 0, low3_d[clip_d], np.nan)
        with np.errstate(invalid="ignore", divide="ignore"):
            dist_ema = np.abs(c - e20_at) / e20_at
        micro_high = df["high"].rolling(cfg.swing_lookback).max().shift(1).to_numpy()
        with np.errstate(invalid="ignore"):
            pullback_ok = (
                (dist_ema <= cfg.pullback_max)
                & (c >= low3_at * (1 + cfg.pullback_max))
                & (c > micro_high)
                & (v >= box_vol * cfg.vol_mult)
            )
        pullback_ok[:1440 + 60] = False
        pullback_ok &= ~winter
        pullback_ok &= htf_ok
        print(f"[long] 回踩形态信号 {int(pullback_ok.sum())} 个")

    print(f"[long] 预计算完成：box 信号 {int(box_ok.sum())} 个，momentum 信号 {int(mom_ok.sum())} 个，"
          f"winter 占比 {winter.mean():.1%}")

    # ---- 主循环 ----
    capital = cfg.total_capital
    margin = cfg.position_size if cfg.position_size > 0 else capital / parts
    risk_cap = capital * cfg.max_risk_per_trade
    cooldown_ms = cfg.cooldown_sec * 1000
    trades: List[dict] = []
    pos: Optional[dict] = None
    last_close_ts = 0
    realized = 0.0
    equity_daily: List[tuple] = []
    day_marker = -1

    for i in range(n):
        ts_i = int(ts[i])
        hi = h[i]
        lo = l[i]
        ci = c[i]

        # 每日末记录一次权益（用当日最后一根收盘价）
        day = ts_i // 86_400_000
        if day != day_marker:
            if day_marker >= 0:
                eq = capital + realized + ((ci - pos["entry"]) * pos["qty"] if pos else 0.0)
                equity_daily.append((ts_i, eq))
            day_marker = day

        # 1) 持仓管理
        if pos is not None:
            r = pos["entry"] - pos["init_stop"]   # 固定用初始风险 R（不随止损上移而缩小）
            if lo <= pos["stop"]:
                pnl = (pos["stop"] - pos["entry"]) * pos["qty"]
                fee = (pos["stop"] + pos["entry"]) * pos["qty"] * cfg.fee_rate
                realized += pnl - fee
                trades.append({"entry_ts": pos["opened_at"], "exit_ts": ts_i, "entry": pos["entry"],
                               "exit": pos["stop"], "qty": pos["qty"], "pnl": pnl - fee,
                               "why": "trail" if (pos.get("trailing") or pos.get("trail_peak", 0) > 0) else "stop",
                               "pattern": pos["pattern"], "reason": pos["reason"]})
                pos = None
                last_close_ts = ts_i
            elif cfg.probe_hours > 0 and not pos.get("armed"):
                # 双层出场：探路窗口内没走出 arm_r 倍风险就主动砍掉（对应「亏了马上砍」）
                if hi >= pos["entry"] + cfg.arm_r * r:
                    pos["armed"] = True
                elif (ts_i - pos["opened_at"]) >= cfg.probe_hours * 60_000:
                    pnl = (ci - pos["entry"]) * pos["qty"]
                    fee = (ci + pos["entry"]) * pos["qty"] * cfg.fee_rate
                    realized += pnl - fee
                    trades.append({"entry_ts": pos["opened_at"], "exit_ts": ts_i, "entry": pos["entry"],
                                   "exit": ci, "qty": pos["qty"], "pnl": pnl - fee,
                                   "why": "probe_fail", "pattern": pos["pattern"], "reason": pos["reason"]})
                    pos = None
                    last_close_ts = ts_i
            elif cfg.tp_frac > 0 and not pos.get("tp_done") and hi >= pos["entry"] + cfg.take_profit_r * r:
                # 分批止盈：达到目标先平掉 tp_frac 比例锁定利润，剩余仓位继续跑，止损移到成本
                part = pos["qty"] * cfg.tp_frac
                px = pos["entry"] + cfg.take_profit_r * r
                pnl = (px - pos["entry"]) * part
                fee = (px + pos["entry"]) * part * cfg.fee_rate
                realized += pnl - fee
                trades.append({"entry_ts": pos["opened_at"], "exit_ts": ts_i, "entry": pos["entry"],
                               "exit": px, "qty": part, "pnl": pnl - fee,
                               "why": "tp_part", "pattern": pos["pattern"], "reason": pos["reason"]})
                pos["qty"] -= part
                pos["tp_done"] = True
                pos["stop"] = max(pos["stop"], pos["entry"])
            elif cfg.trail_mode == "from_peak":
                # 让利润奔跑：达到 trail_after_r 后，从最高点回撤 trail_pct 平仓
                if pos.get("trail_peak", 0.0) > 0 or hi >= pos["entry"] + cfg.trail_after_r * r:
                    pos["trail_peak"] = max(pos.get("trail_peak", pos["entry"]), hi)
                    new_stop = pos["trail_peak"] * (1 - cfg.trail_pct)
                    if new_stop > pos["stop"]:
                        pos["stop"] = new_stop
                    if lo <= pos["stop"]:
                        pnl = (pos["stop"] - pos["entry"]) * pos["qty"]
                        fee = (pos["stop"] + pos["entry"]) * pos["qty"] * cfg.fee_rate
                        realized += pnl - fee
                        trades.append({"entry_ts": pos["opened_at"], "exit_ts": ts_i, "entry": pos["entry"],
                                       "exit": pos["stop"], "qty": pos["qty"], "pnl": pnl - fee,
                                       "why": "trail", "pattern": pos["pattern"], "reason": pos["reason"]})
                        pos = None
                        last_close_ts = ts_i
            elif pos.get("trailing") and hi >= pos["entry"] + cfg.take_profit_r * r:
                pos["trail_peak"] = max(pos.get("trail_peak", pos["entry"]), hi)
                pos["stop"] = max(pos["stop"], pos["trail_peak"] * (1 - cfg.trail_pct))
                if lo <= pos["stop"]:
                    pnl = (pos["stop"] - pos["entry"]) * pos["qty"]
                    fee = (pos["stop"] + pos["entry"]) * pos["qty"] * cfg.fee_rate
                    realized += pnl - fee
                    trades.append({"entry_ts": pos["opened_at"], "exit_ts": ts_i, "entry": pos["entry"],
                                   "exit": pos["stop"], "qty": pos["qty"], "pnl": pnl - fee,
                                   "why": "trail", "pattern": pos["pattern"], "reason": pos["reason"]})
                    pos = None
                    last_close_ts = ts_i
            elif not pos.get("trailing") and hi >= pos["entry"] + cfg.take_profit_r * r:
                if cfg.trail_enabled:
                    pos["trailing"] = True
                    pos["trail_peak"] = hi
                    pos["stop"] = max(pos["stop"], pos["entry"])
                else:
                    tgt = pos["entry"] + cfg.take_profit_r * r
                    pnl = (tgt - pos["entry"]) * pos["qty"]
                    fee = (tgt + pos["entry"]) * pos["qty"] * cfg.fee_rate
                    realized += pnl - fee
                    trades.append({"entry_ts": pos["opened_at"], "exit_ts": ts_i, "entry": pos["entry"],
                                   "exit": tgt, "qty": pos["qty"], "pnl": pnl - fee,
                                   "why": "target", "pattern": pos["pattern"], "reason": pos["reason"]})
                    pos = None
                    last_close_ts = ts_i
            if pos is not None and not pos.get("trailing") and pos.get("trail_peak", 0.0) == 0:
                if hi >= pos["entry"] + cfg.trail_after_r * r:
                    pos["stop"] = max(pos["stop"], pos["entry"] + 0.5 * r)

            # 滚仓：浮盈达到 roll_at_r 后加仓一次，成本抬到加权均价，止损移到成本
            if cfg.roll and pos is not None and not pos.get("rolled"):
                if hi >= pos["entry"] + cfg.roll_at_r * r:
                    add_qty = pos["qty"] * cfg.roll_ratio
                    add_price = pos["entry"] + cfg.roll_at_r * r
                    new_qty = pos["qty"] + add_qty
                    pos["entry"] = (pos["qty"] * pos["entry"] + add_qty * add_price) / new_qty
                    pos["qty"] = new_qty
                    pos["rolled"] = True
                    pos["stop"] = max(pos["stop"], pos["entry"])

        # 2) 信号（空仓 + 冷却满足）
        if pos is None and ts_i - last_close_ts >= cooldown_ms:
            pat = None
            if "box_breakout" in order and box_ok[i]:
                pat = "box_breakout"
            elif "momentum_launch" in order and mom_ok[i]:
                pat = "momentum_launch"
            elif "pullback" in order and pullback_ok[i]:
                pat = "pullback"
            if pat is not None:
                entry = ci
                stop = swing_low[i] * (1 - cfg.stop_buffer)
                if stop > 0 and stop < entry:
                    stop_pct = (entry - stop) / entry
                    if compound:
                        eq_now = capital + realized
                        if eq_now <= 0:
                            continue
                        cur_parts = parts
                        if cfg.dyn_parts:
                            cur_parts = 1 if reg_at[i] >= 3 else (2 if reg_at[i] == 2 else 3)
                        cur_margin = eq_now / cur_parts
                        cur_risk_cap = eq_now * cfg.max_risk_per_trade
                    else:
                        cur_margin = margin
                        cur_risk_cap = risk_cap
                    # 动态杠杆（bit浪浪 四步走）：小资金高杠杆，权益变大主动降杠杆
                    if cfg.dyn_lev:
                        eq_now = capital + realized
                        if eq_now < cfg.dyn_lev_t1:
                            lev = cfg.dyn_lev_l1
                        elif eq_now < cfg.dyn_lev_t2:
                            lev = cfg.dyn_lev_l2
                        else:
                            lev = cfg.dyn_lev_l3
                    else:
                        lev = cfg.leverage
                    if cfg.lev_by_regime:
                        # 按市场阶段限制杠杆：夏（3）> 春（2）> 秋（1）> 冬（0）
                        reg_cap = {3: cfg.lev_summer, 2: cfg.lev_spring,
                                   1: cfg.lev_autumn, 0: cfg.lev_winter}.get(int(reg_at[i]), cfg.lev_autumn)
                        lev = min(lev, reg_cap)
                    if cfg.bear_size_ratio < 1.0 and not np.isnan(ma200_at[i]) and entry < ma200_at[i]:
                        cur_margin *= cfg.bear_size_ratio   # 熊市（年线下方）减仓，仍保留参与权
                    qty = cur_margin * lev / entry
                    risk = (entry - stop) * qty
                    if 0 < stop_pct <= cfg.max_stop_pct and risk <= cur_risk_cap:
                        pos = {"entry": entry, "stop": stop, "init_stop": stop, "qty": qty, "opened_at": ts_i,
                               "pattern": pat, "trailing": False, "trail_peak": 0.0,
                               "armed": cfg.probe_hours <= 0,
                               "reason": f"{pat} stop_pct={stop_pct:.2%}"}

    # 收尾：如果最后还持仓，按最后收盘价平掉
    if pos is not None:
        pnl = (c[-1] - pos["entry"]) * pos["qty"]
        fee = (c[-1] + pos["entry"]) * pos["qty"] * cfg.fee_rate
        realized += pnl - fee
        trades.append({"entry_ts": pos["opened_at"], "exit_ts": int(ts[-1]), "entry": pos["entry"],
                       "exit": c[-1], "qty": pos["qty"], "pnl": pnl - fee, "why": "eod",
                       "pattern": pos["pattern"], "reason": pos["reason"]})
        pos = None
    if day_marker >= 0:
        equity_daily.append((int(ts[-1]), capital + realized))

    return trades, equity_daily


def summarize(cfg: Config, trades: List[dict], equity_daily: List[tuple], ts0: int, ts1: int) -> dict:
    capital = cfg.total_capital
    n = len(trades)
    if n == 0:
        return {"trades": 0}
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in losses)
    avg_win = gross_win / len(wins) if wins else 0.0
    avg_loss = gross_loss / len(losses) if losses else 0.0

    eq = np.array([e for _, e in equity_daily])
    peak = np.maximum.accumulate(eq)
    dd = (peak - eq) / peak
    mdd = float(dd.max()) if len(dd) else 0.0

    years = (ts1 - ts0) / (365.25 * 86400 * 1000)
    final = capital + sum(t["pnl"] for t in trades)
    cagr = (final / capital) ** (1 / years) - 1 if years > 0 and final > 0 else -1.0

    # 逐年
    by_year: Dict[int, dict] = {}
    for t in trades:
        y = datetime.fromtimestamp(t["exit_ts"] / 1000, tz=timezone.utc).year
        d = by_year.setdefault(y, {"trades": 0, "pnl": 0.0, "wins": 0})
        d["trades"] += 1
        d["pnl"] += t["pnl"]
        if t["pnl"] > 0:
            d["wins"] += 1

    # 按平仓时间排序算复利
    return {
        "trades": n, "win_rate": len(wins) / n, "pnl": sum(t["pnl"] for t in trades),
        "avg_win": avg_win, "avg_loss": avg_loss,
        "payoff": (avg_win / avg_loss) if avg_loss else float("inf"),
        "profit_factor": (gross_win / gross_loss) if gross_loss else float("inf"),
        "max_drawdown": mdd, "final": final, "years": years, "cagr": cagr,
        "by_year": by_year, "equity": eq,
        "by_pattern": {p: sum(1 for t in trades if t["pattern"] == p) for p in set(t["pattern"] for t in trades)},
    }


def main():
    p = argparse.ArgumentParser(description="多年 1m 数据长周期回测")
    p.add_argument("--data", default="data/BTCUSDT_1m.npz")
    p.add_argument("--capital", type=float, default=3000.0)
    p.add_argument("--leverage", type=float, default=5.0)
    p.add_argument("--patterns", default="box_breakout,momentum_launch")
    p.add_argument("--trail", type=int, default=1, choices=[0, 1])
    p.add_argument("--tp-r", type=float, default=0.0)
    p.add_argument("--compound", action="store_true", help="复利模式：每笔按当前权益/parts 计算保证金")
    p.add_argument("--parts", type=int, default=3, help="资金分几份（默认 3：一份做保证金；2=半仓；1=全仓）")
    p.add_argument("--risk-pct", type=float, default=0.0, help="单笔风险上限（占总资金比例，0=用默认 0.02）")
    p.add_argument("--resample", type=int, default=1, help="把 1m 聚合成 N 分钟作为信号周期（1=原始 1m）")
    p.add_argument("--out", default="data/bt_long_trades.csv")
    p.add_argument("--start", default="", help="起始日期 YYYY-MM-DD（按数据裁剪）")
    p.add_argument("--end", default="", help="结束日期 YYYY-MM-DD（按数据裁剪）")
    args = p.parse_args()

    cfg = Config()
    cfg.total_capital = args.capital
    cfg.leverage = args.leverage
    cfg.patterns = args.patterns
    cfg.trail_enabled = bool(args.trail)
    if args.tp_r:
        cfg.take_profit_r = args.tp_r
    if args.risk_pct > 0:
        cfg.max_risk_per_trade = args.risk_pct

    ts, o, h, l, c, v = load_data(args.data)
    if args.start or args.end:
        from datetime import datetime as _dt, timezone as _tz
        s_ms = int(_dt.strptime(args.start, "%Y-%m-%d").replace(tzinfo=_tz.utc).timestamp() * 1000) if args.start else -1
        e_ms = int(_dt.strptime(args.end, "%Y-%m-%d").replace(tzinfo=_tz.utc).timestamp() * 1000) if args.end else 1 << 62
        m = (ts >= s_ms) & (ts < e_ms)
        ts, o, h, l, c, v = ts[m], o[m], h[m], l[m], c[m], v[m]
        print(f"[long] 时间窗口裁剪：{args.start or '起始'} ~ {args.end or '至今'}，剩 {len(ts)} 根")
    t0 = time.time()
    trades, equity = run_backtest(cfg, ts, o, h, l, c, v, compound=args.compound, resample=args.resample, parts=args.parts)
    st = summarize(cfg, trades, equity, int(ts[0]), int(ts[-1]))
    el = time.time() - t0

    print(f"\n===== 长周期回测结果（{el:.1f}s）=====")
    if st["trades"] == 0:
        print("没有产生任何交易")
    else:
        print(f"区间: {datetime.fromtimestamp(ts[0]/1000, tz=timezone.utc):%Y-%m-%d} ~ "
              f"{datetime.fromtimestamp(ts[-1]/1000, tz=timezone.utc):%Y-%m-%d} ({st['years']:.2f} 年)")
        print(f"模式: {'复利（每笔按当前权益/%d）' % args.parts if args.compound else '固定仓位（每份 = 初始资金/%d）' % args.parts}")
        print(f"交易笔数: {st['trades']}  形态分布: {st['by_pattern']}")
        print(f"胜率: {st['win_rate']:.2%}")
        print(f"净盈亏: {st['pnl']:+.2f} U  期末权益: {st['final']:.2f} U (初始 {args.capital:.0f} U, "
              f"累计 {st['final']/args.capital-1:+.1%})")
        print(f"年化收益(CAGR): {st['cagr']:.2%}  最大回撤: {st['max_drawdown']:.2%}")
        print(f"平均盈利: {st['avg_win']:.2f} U / 平均亏损: {st['avg_loss']:.2f} U")
        print(f"盈亏比: {st['payoff']:.2f} / 利润因子: {st['profit_factor']:.2f}")
        print("\n逐年（按平仓年份，已实现盈亏）：")
        print(f"{'年份':<6}{'笔数':>6}{'胜率':>8}{'盈亏(U)':>14}")
        for y in sorted(st["by_year"]):
            d = st["by_year"][y]
            print(f"{y:<6}{d['trades']:>6}{d['wins']/d['trades']:>8.1%}{d['pnl']:>+14.1f}")

    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["entry_ts", "exit_ts", "entry", "exit", "qty", "pnl", "why", "pattern", "reason"])
            w.writeheader()
            for t in trades:
                w.writerow(t)
        eq_path = os.path.splitext(args.out)[0] + "_equity.csv"
        with open(eq_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["ts", "equity"])
            w.writerows(equity)
        print(f"\n逐笔成交: {args.out}\n资金曲线: {eq_path}")


if __name__ == "__main__":
    main()
