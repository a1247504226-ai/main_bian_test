"""「热点爆发点 + 重仓 + 涨不动就走」多币回测引擎（bit浪浪 山寨利润规则化）。

把四条习惯逐条量化：
  1) 热点窗口：3日涨幅 / 成交额突增 / 30日新高 / 相对BTC强度 -> 触发后 N 天只允许交易该币，
     其余时间完全不碰；每日按「动量+量能+相对强度」打分，只打前 TOP_N 名
  2) 共振：BTC 日线 EMA20 > EMA60 且收盘在 EMA20 上，才开放交易
  3) 爆发点重仓：1h 突破 20 根高点 + 量能放大 + 均线多头，权益/parts 做保证金、山寨 5x
  4) 涨不动立刻走：ATR 止损 + 日线收盘跌破 EMA(exit_ema_d) 且较峰值回落 -> 离场；持仓上限

数据：data/alts_1h/*.npz（1h K线 + USDT 成交额），由 fetch_alts.py 拉取
"""
from __future__ import annotations

import argparse
import csv
import os
from datetime import datetime, timezone

import numpy as np

DATA_DIR = "data/alts_1h"


def ema(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan, dtype=np.float64)
    if len(x) < n:
        return out
    a = 2.0 / (n + 1.0)
    out[n - 1] = float(np.mean(x[:n]))
    for i in range(n, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def rolling_max(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan, dtype=np.float64)
    for i in range(n, len(x)):
        out[i] = np.max(x[i - n:i])
    return out


def rolling_mean(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan, dtype=np.float64)
    cs = np.concatenate([[0.0], np.cumsum(x)])
    out[n - 1:] = (cs[n:] - cs[:-n]) / n
    return out


def atr(h: np.ndarray, l: np.ndarray, c: np.ndarray, n: int = 14) -> np.ndarray:
    prev = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum.reduce([h - l, np.abs(h - prev), np.abs(l - prev)])
    return rolling_mean(tr, n)


def daily_bars(ts: np.ndarray, o: np.ndarray, h: np.ndarray, l: np.ndarray,
               c: np.ndarray, qv: np.ndarray):
    day = ts // 86_400_000
    days, first = np.unique(day, return_index=True)
    last = np.append(first[1:], len(ts)) - 1
    return {
        "ts": ts[first], "open": o[first],
        "high": np.array([h[first[k]:last[k] + 1].max() for k in range(len(first))]),
        "low": np.array([l[first[k]:last[k] + 1].min() for k in range(len(first))]),
        "close": c[last], "qvol": np.array([qv[first[k]:last[k] + 1].sum() for k in range(len(first))]),
    }


class Asset:
    def __init__(self, symbol: str, path: str):
        self.symbol = symbol
        z = np.load(path)
        self.ts = z["ts"]
        self.o, self.h, self.l, self.c, self.v, self.qv = (
            z["open"], z["high"], z["low"], z["close"], z["volume"], z["qvol"])
        self.n = len(self.ts)
        self.e10 = ema(self.c, 10)
        self.e20 = ema(self.c, 20)
        self.e60 = ema(self.c, 60)
        self.atr14 = atr(self.h, self.l, self.c, 14)
        self.hi20 = rolling_max(self.h, 20)
        self.qv20 = rolling_mean(self.qv, 20)
        self.d = daily_bars(self.ts, self.o, self.h, self.l, self.c, self.qv)
        dc = self.d["close"]
        self.d_e10 = ema(dc, 10)
        self.d_e20 = ema(dc, 20)
        self.d_e30 = ema(dc, 30)
        self.d_e60 = ema(dc, 60)
        self.d_hi30 = rolling_max(dc, 30)
        self.d_qv20 = rolling_mean(self.d["qvol"], 20)
        self.d_ret3 = np.full(len(dc), np.nan)
        self.d_ret3[3:] = dc[3:] / dc[:-3] - 1.0
        self.d["ret3"] = self.d_ret3
        self.d_score = np.full(len(dc), -1e9)
        self.hot_until = np.zeros(len(dc), dtype=np.int64)


class Params:
    def __init__(self, **kw):
        # 热点窗口（选币层）
        self.hot_ret3 = 0.20          # 3日涨幅门槛
        self.hot_qvol = 3.0           # 成交额相对 20 日均值倍数
        self.hot_rs = 0.15            # 相对 BTC 3日超额
        self.min_qvol = 0.0           # 20日日均成交额下限（U），过滤流动性差的老山寨
        self.qvol_weight = 0.0        # 打分中 log10(当日成交额) 的权重（0=纯动量打分）
        self.pool_size = 50           # >0 时每天只保留排名前 N 的「热门池」（模拟热点榜）
        self.pool_mode = "qvol"       # qvol=绝对成交额排名；heat=涨幅×成交额突增热度排名
        self.hot_days = 7             # 触发后热点窗口持续天数
        self.min_hot_coins = 0        # 全市场热度广度：当日新触发热点的币数不足则不开仓（0=关闭）
        self.top_n = 3                # 每日最多允许几个最强标的进场
        # 共振
        self.btc_resonance = True
        self.btc_min_ret30 = 0.0      # BTC 30日涨幅下限（宏观牛市开关）
        # 进场（爆发点）
        self.break_vol = 1.8          # 1h 量能倍数
        self.min_1h_ret = 0.008       # 1h 最小涨幅
        self.stop_atr = 3.0           # 初始止损 = N * ATR14(1h)
        self.stop_min = 0.03
        self.stop_max = 0.35
        # 仓位
        self.capital = 1000.0
        self.parts = 8                # 山寨分 8 份，1 份做保证金（3 并发 ≈ 37% 仓位）
        self.leverage = 5.0           # 山寨 <= 5x
        self.risk_cap = 0.60          # 单笔最大亏损占权益比例
        self.fee = 0.0005             # 单边 taker
        self.max_pos = 3
        # 离场（涨不动立刻走，按日线级结构）
        self.exit_ema_d = 10          # 日线 EMA 周期
        self.exit_drop = 0.15         # 需较持仓期收盘峰值回落该比例才判「涨不动」
        self.trail_pct = 0.0          # >0 额外启用峰值回撤追踪止盈
        self.trail_atr = 0.0          # >0 时浮盈达 1R 后止损上移到 peak_close - trail_atr*ATR（保本+追踪）
        self.max_hold_days = 60       # 最长持仓天数
        # 双层出场：探路窗口内没启动就主动砍，启动了才升级为长单
        self.probe_hours = 12         # >0 时开仓后 N 小时内未达 arm_pct 则按「探路失败」平仓
        self.arm_pct = 0.015          # 探路成功所需的浮盈比例（1.5%）
        self.arm_r = 0.0              # >0 时浮盈达 arm_r*R 即视为启动（与 arm_pct 二选一）
        self.probe_qty_ratio = 1.0    # 探路阶段仓位比例（<1 表示先用小仓探路，启动后再补到满仓）
        self.dd_limit = 0.15          # >0 时总权益从峰值回撤超过该值触发熔断（0=关闭）
        self.dd_pause_days = 0        # 0=熔断后永久停机（需人工重启）；>0=暂停 N 天后重置基准恢复
        for k, v in kw.items():
            setattr(self, k, v)


def load_assets(symbols=None, data_dir=DATA_DIR):
    if not os.path.isdir(data_dir):
        raise SystemExit(f"数据目录不存在: {data_dir}，先运行 python fetch_alts.py")
    files = sorted(f for f in os.listdir(data_dir) if f.endswith(".npz"))
    if symbols:
        want = set(symbols)
        files = [f for f in files if f[:-4] in want]
    return {f[:-4]: Asset(f[:-4], os.path.join(data_dir, f)) for f in files}


def compute_hot(assets: dict, p: Params, btc: Asset):
    """触发热点窗口 + 每日强弱打分。"""
    btc_ret3 = np.nan_to_num(btc.d["ret3"], nan=0.0)
    nd_btc = len(btc.d["ts"])

    # 动态热门池：每天按当日 USDT 成交额排名取前 pool_size（模拟 AICoin / 交易所热门榜）
    pools = None
    if p.pool_size > 0:
        qmat = np.zeros((nd_btc, len(assets)), dtype=np.float64)
        syms = sorted(assets.keys())
        for si, sym in enumerate(syms):
            a = assets[sym]
            qv = np.interp(btc.d["ts"], a.d["ts"], a.d["qvol"], left=0.0, right=0.0)
            if p.pool_mode == "heat":
                ret3 = np.nan_to_num(np.interp(btc.d["ts"], a.d["ts"], a.d["ret3"], left=0.0, right=0.0), nan=0.0)
                q20 = np.interp(btc.d["ts"], a.d["ts"], a.d_qv20, left=0.0, right=0.0)
                qm = np.where(q20 > 0, qv / np.maximum(q20, 1.0), 0.0)
                qv = np.clip(ret3, 0, 5) * np.clip(qm, 0, 10)
            qmat[:, si] = qv
        pools = []
        for di in range(nd_btc):
            row = qmat[di]
            top = np.argsort(-row)[:p.pool_size]
            pools.append(set(syms[k] for k in top if row[k] > 0))

    for sym, a in assets.items():
        if sym == "BTCUSDT":
            continue
        ret3 = np.nan_to_num(a.d["ret3"], nan=0.0)
        qmult = a.d["qvol"] / np.where(a.d_qv20 > 0, a.d_qv20, np.inf)
        btc_r3 = np.interp(a.d["ts"], btc.d["ts"], btc_ret3, left=0.0, right=0.0)
        rs = ret3 - btc_r3
        newhigh = a.d["close"] >= a.d_hi30 * 0.999
        liq = a.d_qv20 >= p.min_qvol
        if pools is not None:
            pidx = np.clip(np.searchsorted(btc.d["ts"], a.d["ts"], side="right") - 1, 0, nd_btc - 1)
            pool_mask = np.array([sym in pools[int(di)] for di in pidx], dtype=bool)
            liq = liq & pool_mask
        hot = (ret3 >= p.hot_ret3) & (qmult >= p.hot_qvol) & newhigh & (rs >= p.hot_rs) & liq
        qscore = np.log10(np.maximum(a.d["qvol"], 1.0)) * p.qvol_weight
        a.d_score = np.where(hot, np.clip(ret3, -1, 5) * 2.0
                             + np.clip(qmult, 0, 10) * 0.3 + np.clip(rs, -1, 5) + qscore, -1e9)
        a.d_hot = hot
        nd = len(a.d["ts"])
        until = np.zeros(nd, dtype=np.int64)
        for i in range(nd):
            if hot[i]:
                until[i:i + p.hot_days + 1] = np.maximum(
                    until[i:i + p.hot_days + 1], a.d["ts"][i] + p.hot_days * 86_400_000)
        a.hot_until = until

    # 全市场热度广度：每日「新触发热点」的币数（按 BTC 日线对齐）
    breadth = {}
    for sym, a in assets.items():
        if sym == "BTCUSDT":
            continue
        for t, flag in zip(a.d["ts"], a.d_hot):
            if flag:
                breadth[int(t)] = breadth.get(int(t), 0) + 1
    btc.d_breadth = np.array([breadth.get(int(t), 0) for t in btc.d["ts"]], dtype=np.int32)


def btc_bullish(btc: Asset, ts: int, min_ret30: float = 0.0) -> bool:
    idx = int(np.searchsorted(btc.d["ts"], ts, side="right")) - 2
    if idx < 61:
        return False
    if not (btc.d_e20[idx] > btc.d_e60[idx] and btc.d["close"][idx] > btc.d_e20[idx]):
        return False
    if min_ret30 > 0 and idx >= 30:
        if btc.d["close"][idx] / btc.d["close"][idx - 30] - 1 < min_ret30:
            return False
    return True


def is_hot(a: Asset, ts: int) -> bool:
    idx = int(np.searchsorted(a.d["ts"], ts, side="right")) - 2
    return idx >= 0 and ts <= a.hot_until[idx]


def run(assets: dict, p: Params, start_ms: int, end_ms: int, only_symbols=None):
    btc = assets["BTCUSDT"]
    compute_hot(assets, p, btc)
    ema_map = {10: "d_e10", 20: "d_e20", 30: "d_e30"}
    exit_field = ema_map.get(p.exit_ema_d, "d_e20")

    clock = btc.ts
    i0 = max(int(np.searchsorted(clock, start_ms)), 200)
    i1 = min(int(np.searchsorted(clock, end_ms)), len(clock) - 1)

    equity = p.capital
    peak = equity          # 回撤保护基准（暂停后可重置，对应「亏了忘掉亏损重新开始」）
    global_peak = equity   # 全局峰值（仅用于统计最大回撤）
    mdd = 0.0
    pos = {}
    trades = []
    eq_curve = []
    rej_risk = 0
    rej_btc = 0
    dd_pause_until = 0
    allow = set(only_symbols) if only_symbols else set(assets.keys())

    for i in range(i0, i1 + 1):
        ts = int(clock[i])
        # ---- 1) 持仓管理 ----
        for sym in list(pos.keys()):
            q = pos[sym]
            a = assets[sym]
            j = int(np.searchsorted(a.ts, ts))
            if j >= a.n or int(a.ts[j]) != ts:
                continue
            cl, lo, hi = float(a.c[j]), float(a.l[j]), float(a.h[j])
            di = int(np.searchsorted(a.d["ts"], ts, side="right")) - 2
            if di < 0:
                continue
            hold_d = (ts - q["ts_entry"]) / 86_400_000
            q["peak_c"] = max(q["peak_c"], cl)

            # 双层出场：探路阶段判定是否「启动」，启动了才升级为长单
            if p.probe_hours > 0 and not q["armed"]:
                init_r = q["entry"] - q["stop"]
                armed = ((cl - q["entry"]) >= p.arm_r * init_r if p.arm_r > 0
                         else (cl - q["entry"]) / q["entry"] >= p.arm_pct)
                if armed:
                    q["armed"] = True

            trail_stop = q["stop"]
            init_r = q["entry"] - q["stop"]
            if p.trail_atr > 0 and q["peak_c"] >= q["entry"] + init_r:
                trail_stop = max(q["stop"], q["entry"],
                                 q["peak_c"] - p.trail_atr * float(q["atr"]))
            elif p.trail_pct > 0 and q["peak_c"] >= q["entry"] * 1.02:
                trail_stop = max(q["stop"], q["entry"], q["peak_c"] * (1 - p.trail_pct))

            exit_sig = (di >= 2 and cl < float(getattr(a, exit_field)[di])
                        and cl < q["peak_c"] * (1 - p.exit_drop))
            if lo <= trail_stop:
                px, why = trail_stop, ("stop" if trail_stop <= q["stop"] * 1.0001 else "trail")
            elif exit_sig:
                px, why = cl, "ema"
            elif (p.probe_hours > 0 and not q["armed"]
                  and (ts - q["ts_entry"]) >= p.probe_hours * 3600_000):
                px, why = cl, "probe_fail"
            elif hold_d >= p.max_hold_days:
                px, why = cl, "timeout"
            else:
                continue
            qty = q["qty"]
            pnl = (px - q["entry"]) * qty - (px + q["entry"]) * qty * p.fee
            equity += pnl
            trades.append({
                "symbol": sym, "entry_ts": q["ts_entry"], "exit_ts": ts,
                "entry": q["entry"], "exit": px, "qty": qty, "pnl": pnl,
                "pnl_pct": (px - q["entry"]) / q["entry"], "why": why,
                "hold_h": round(hold_d * 24, 1), "stop": q["stop"], "score": q["score"],
            })
            del pos[sym]

        peak = max(peak, equity)
        global_peak = max(global_peak, equity)
        mdd = max(mdd, (global_peak - equity) / global_peak)
        if p.dd_limit > 0 and peak > 0 and (peak - equity) / peak >= p.dd_limit:
            if p.dd_pause_days <= 0:
                dd_pause_until = 1 << 62   # 永久熔断，等待人工确认（对应「上头就关机」）
            elif ts >= dd_pause_until:
                dd_pause_until = ts + p.dd_pause_days * 86_400_000
                peak = equity
        eq_curve.append((ts, equity))

        # ---- 2) 新信号 ----
        if ts < start_ms or ts > end_ms or equity <= 0 or len(pos) >= p.max_pos:
            continue
        if ts < dd_pause_until:
            continue
        if p.btc_resonance and not btc_bullish(btc, ts, p.btc_min_ret30):
            rej_btc += 1
            continue
        bdi = int(np.searchsorted(btc.d["ts"], ts, side="right")) - 2
        if p.min_hot_coins > 0 and bdi >= 0 and btc.d_breadth[bdi] < p.min_hot_coins:
            continue

        di = int(np.searchsorted(btc.d["ts"], ts, side="right")) - 2
        cands = []
        for sym in allow:
            if sym == "BTCUSDT" or sym in pos:
                continue
            a = assets[sym]
            if not is_hot(a, ts):
                continue
            sd = int(np.searchsorted(a.d["ts"], ts, side="right")) - 2
            if 0 <= sd < len(a.d_score):
                cands.append((float(a.d_score[sd]), sym))
        cands.sort(reverse=True)
        top_syms = set(s for _, s in cands[:p.top_n])

        for score, sym in cands:
            if sym not in top_syms or len(pos) >= p.max_pos:
                continue
            a = assets[sym]
            j = int(np.searchsorted(a.ts, ts, side="left"))
            if j < 61 or j >= a.n or int(a.ts[j]) != ts:
                continue
            c, o, qv = float(a.c[j]), float(a.o[j]), float(a.qv[j])
            if not (c > float(a.hi20[j - 1]) and qv >= float(a.qv20[j - 1]) * p.break_vol):
                continue
            if not (float(a.e20[j]) > float(a.e60[j]) and c > float(a.e20[j])):
                continue
            if (c - o) / o < p.min_1h_ret:
                continue
            atr_v = float(a.atr14[j])
            if atr_v <= 0:
                continue
            stop = c - p.stop_atr * atr_v
            stop_pct = (c - stop) / c
            if stop_pct < p.stop_min or stop_pct > p.stop_max:
                continue
            margin = equity / p.parts
            qty = margin * p.leverage / c
            if (c - stop) * qty > equity * p.risk_cap:
                rej_risk += 1
                continue
            pos[sym] = {
                "ts_entry": ts, "entry": c, "stop": stop, "qty": qty,
                "atr": atr_v, "peak_c": c, "score": score, "armed": p.probe_hours <= 0,
            }

    for sym, q in pos.items():
        a = assets[sym]
        c = float(a.c[-1])
        pnl = (c - q["entry"]) * q["qty"] - (c + q["entry"]) * q["qty"] * p.fee
        equity += pnl
        trades.append({"symbol": sym, "entry_ts": q["ts_entry"], "exit_ts": int(a.ts[-1]),
                       "entry": q["entry"], "exit": c, "qty": q["qty"], "pnl": pnl,
                       "pnl_pct": (c - q["entry"]) / q["entry"], "why": "eod",
                       "hold_h": round((int(a.ts[-1]) - q["ts_entry"]) / 3600_000, 1),
                       "stop": q["stop"], "score": q["score"]})
    return trades, eq_curve, equity, mdd, rej_risk, rej_btc


def stats(trades, eq_curve, equity, mdd, capital):
    n = len(trades)
    if n == 0:
        return {"trades": 0}
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    gross_w = sum(wins)
    gross_l = abs(sum(losses))
    years = max(1e-9, (eq_curve[-1][0] - eq_curve[0][0]) / (365.25 * 86_400_000))
    cagr = (equity / capital) ** (1 / years) - 1 if equity > 0 else -1.0
    by_year, by_symbol = {}, {}
    for t in trades:
        y = datetime.fromtimestamp(t["exit_ts"] / 1000, tz=timezone.utc).year
        d = by_year.setdefault(y, {"trades": 0, "wins": 0, "pnl": 0.0})
        d["trades"] += 1
        d["wins"] += int(t["pnl"] > 0)
        d["pnl"] += t["pnl"]
        d2 = by_symbol.setdefault(t["symbol"], {"trades": 0, "pnl": 0.0})
        d2["trades"] += 1
        d2["pnl"] += t["pnl"]
    return {
        "trades": n, "win_rate": len(wins) / n,
        "avg_win": np.mean(wins) if wins else 0.0,
        "avg_loss": np.mean(losses) if losses else 0.0,
        "payoff": (np.mean(wins) / abs(np.mean(losses))) if wins and losses else 0.0,
        "pf": gross_w / gross_l if gross_l > 0 else 0.0,
        "equity": equity, "multiple": equity / capital, "cagr": cagr,
        "mdd": mdd, "years": years,
        "avg_hold_h": np.mean([t["hold_h"] for t in trades]),
        "by_year": by_year, "by_symbol": by_symbol,
        "by_why": {w: sum(1 for t in trades if t["why"] == w) for w in set(t["why"] for t in trades)},
    }


def main():
    p = argparse.ArgumentParser(description="山寨爆发点策略多币回测")
    p.add_argument("--start", default="2022-05-01")
    p.add_argument("--end", default="2024-07-01")
    p.add_argument("--full", action="store_true", help="全周期 2022-01 至今")
    p.add_argument("--symbols", default="", help="逗号分隔，限定标的")
    p.add_argument("--capital", type=float, default=1000.0)
    p.add_argument("--parts", type=int, default=8)
    p.add_argument("--leverage", type=float, default=5.0)
    p.add_argument("--max-pos", type=int, default=3)
    p.add_argument("--top-n", type=int, default=3)
    p.add_argument("--min-hot-coins", type=int, default=0, help="全市场当日新触发热点的币数下限（熊市自动关机）")
    p.add_argument("--btc-min-ret30", type=float, default=0.0, help="BTC 30日涨幅下限（宏观牛市开关）")
    p.add_argument("--hot-days", type=int, default=7)
    p.add_argument("--hot-ret3", type=float, default=0.20)
    p.add_argument("--hot-qvol", type=float, default=3.0)
    p.add_argument("--min-qvol", type=float, default=0.0, help="20日日均成交额下限（U），过滤低流动性币")
    p.add_argument("--qvol-weight", type=float, default=0.0, help="打分中 log10(成交额) 权重")
    p.add_argument("--pool-size", type=int, default=50, help="每日成交额排名前 N 的热门池（模拟热点榜）")
    p.add_argument("--break-vol", type=float, default=1.8)
    p.add_argument("--stop-atr", type=float, default=3.0)
    p.add_argument("--stop-max", type=float, default=0.35)
    p.add_argument("--risk-cap", type=float, default=0.60)
    p.add_argument("--exit-ema-d", type=int, default=10)
    p.add_argument("--exit-drop", type=float, default=0.15)
    p.add_argument("--trail-pct", type=float, default=0.0)
    p.add_argument("--trail-atr", type=float, default=0.0)
    p.add_argument("--dd-limit", type=float, default=0.15)
    p.add_argument("--dd-pause-days", type=int, default=0, help="0=回撤熔断后永久停机；>0=暂停N天后恢复")
    p.add_argument("--max-hold-days", type=int, default=60)
    p.add_argument("--probe-hours", type=int, default=12, help=">0 时探路窗口：N小时内未启动则主动砍掉")
    p.add_argument("--arm-pct", type=float, default=0.015, help="探路成功所需浮盈比例")
    p.add_argument("--arm-r", type=float, default=0.0, help=">0 时按 R 倍数判定启动（替代 arm-pct）")
    p.add_argument("--out", default="")
    args = p.parse_args()

    syms = [s.strip() for s in args.symbols.split(",") if s.strip()] or None
    assets = load_assets(syms)
    if "BTCUSDT" not in assets:
        assets["BTCUSDT"] = Asset("BTCUSDT", os.path.join(DATA_DIR, "BTCUSDT.npz"))

    p = Params(capital=args.capital, parts=args.parts, leverage=args.leverage,
               max_pos=args.max_pos, top_n=args.top_n, min_hot_coins=args.min_hot_coins,
               btc_min_ret30=args.btc_min_ret30,
               hot_days=args.hot_days, hot_ret3=args.hot_ret3,
               hot_qvol=args.hot_qvol, min_qvol=args.min_qvol,
               qvol_weight=args.qvol_weight, pool_size=args.pool_size,
               break_vol=args.break_vol,
               stop_atr=args.stop_atr, stop_max=args.stop_max, risk_cap=args.risk_cap,
               exit_ema_d=args.exit_ema_d, exit_drop=args.exit_drop,
               trail_pct=args.trail_pct, trail_atr=args.trail_atr,
               dd_limit=args.dd_limit, dd_pause_days=args.dd_pause_days,
               max_hold_days=args.max_hold_days, probe_hours=args.probe_hours,
               arm_pct=args.arm_pct, arm_r=args.arm_r)
    start_ms = int(datetime.strptime("2022-01-01" if args.full else args.start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
    end_ms = int((datetime.now(timezone.utc) if args.full else datetime.strptime(args.end, "%Y-%m-%d").replace(tzinfo=timezone.utc)).timestamp() * 1000)

    t0 = datetime.now()
    trades, eq_curve, equity, mdd, r_risk, r_btc = run(assets, p, start_ms, end_ms, syms)
    st = stats(trades, eq_curve, equity, mdd, p.capital)
    print(f"===== 山寨爆发点回测（{len(assets)} 标的，{(datetime.now()-t0).total_seconds():.1f}s）=====")
    if st["trades"] == 0:
        print("没有产生任何交易")
        return
    print(f"区间: {datetime.fromtimestamp(eq_curve[0][0]/1000, tz=timezone.utc):%Y-%m-%d} ~ "
          f"{datetime.fromtimestamp(eq_curve[-1][0]/1000, tz=timezone.utc):%Y-%m-%d}")
    print(f"笔数: {st['trades']}  胜率: {st['win_rate']:.2%}  盈亏比: {st['payoff']:.2f}  利润因子: {st['pf']:.2f}")
    print(f"初始 {p.capital:.0f}U -> 期末 {st['equity']:.2f}U ({st['multiple']:.2f}x)  "
          f"年化 {st['cagr']:.2%}  最大回撤 {st['mdd']:.2%}  平均持仓 {st['avg_hold_h']:.1f}h")
    print(f"离场: {st['by_why']}  风控拒单: risk={r_risk} btc={r_btc}")
    print("\n逐年：")
    for y in sorted(st["by_year"]):
        d = st["by_year"][y]
        print(f"  {y}: {d['trades']:>4}笔 胜率{d['wins']/d['trades']:>6.1%} 盈亏{d['pnl']:>+12.1f}U")
    print("\n按标的盈亏（前 15）：")
    for sym, d in sorted(st["by_symbol"].items(), key=lambda kv: -kv[1]["pnl"])[:15]:
        print(f"  {sym:<14} {d['trades']:>4}笔 {d['pnl']:>+12.1f}U")
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["symbol", "entry_ts", "exit_ts", "entry", "exit", "qty",
                                              "pnl", "pnl_pct", "why", "hold_h", "stop", "score"])
            w.writeheader()
            w.writerows(trades)
        eq_path = args.out.replace(".csv", "") + "_equity.csv"
        with open(eq_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["ts", "equity"])
            w.writerows(eq_curve)
        print(f"\n导出: {args.out} / {eq_path}")


if __name__ == "__main__":
    main()
