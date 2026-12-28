"""阶段1「高频短线」复刻：按 60 笔真实交割单反推的开仓形态。

真实特征（2022-05-24~05-30，7 天 60 笔，+4910U，胜率 58.3%，盈亏比 2.69）：
  20根1m箱体中部(pos≈0.51)、缩量(vol≈0.55×均量)、前1~3h几乎没动、多空双向、
  10~30x、中位持仓4分钟、margin≈1200U。
"""
from __future__ import annotations

import argparse
import os
from datetime import datetime, timezone

import numpy as np

from backtest_breakout import atr, ema, rolling_mean

PAIRS = ["BTCUSDT", "ETHUSDT", "GMTUSDT", "LUNAUSDT", "FTMUSDT", "SANDUSDT", "PEOPLEUSDT"]


def load_1m(sym):
    for d, name in (("data/probe_1m", sym + ".npz"), ("data", sym + "_1m.npz")):
        p = os.path.join(d, name)
        if os.path.exists(p):
            z = np.load(p)
            qv = z["qvol"] if "qvol" in z.files else z["volume"]
            return z["ts"], z["open"], z["high"], z["low"], z["close"], z["volume"], qv
    return None


class Params:
    def __init__(self, **kw):
        self.lookback = 20           # 箱体回看 1m 根数
        self.vol_mult = 1.0          # 成交量上限倍数（缩量）
        self.box_max = 0.10          # 箱体最大振幅
        self.entry_lo = 0.20         # 多单：pos_in_box 低于该值
        self.entry_hi = 0.80         # 空单：pos_in_box 高于该值
        self.trend_max = 0.03        # 前 60 根涨幅绝对值上限（震荡）
        self.stop_atr = 1.5          # 止损 = N * ATR14(1m)
        self.stop_min = 0.0015
        self.stop_max = 0.02
        self.tp_r = 2.0              # 止盈 R 倍数
        self.max_hold_min = 30       # 时间止损（分钟）
        self.leverage = 20.0
        self.parts = 1               # 1=全仓一份保证金；2=半仓
        self.max_pos = 1
        self.capital = 1000.0
        self.fee = 0.0005
        self.only_long = False
        for k, v in kw.items():
            setattr(self, k, v)


def run(assets, p: Params, start_ms: int, end_ms: int):
    syms = sorted(assets.keys())
    clock = assets[syms[0]]["ts"]
    i0 = max(int(np.searchsorted(clock, start_ms)), 100)
    i1 = min(int(np.searchsorted(clock, end_ms)), len(clock) - 1)

    equity = p.capital
    peak = equity
    mdd = 0.0
    pos = {}
    trades = []
    eq_curve = []

    for i in range(i0, i1 + 1):
        ts = int(clock[i])
        # ---- 持仓管理 ----
        for sym in list(pos.keys()):
            q = pos[sym]
            a = assets[sym]
            j = int(np.searchsorted(a["ts"], ts))
            if j >= a["n"] or int(a["ts"][j]) != ts:
                continue
            hi, lo, cl = float(a["h"][j]), float(a["l"][j]), float(a["c"][j])
            side = q["side"]
            unfavorable = lo if side > 0 else hi
            favorable = hi if side > 0 else lo
            if (side > 0 and unfavorable <= q["stop"]) or (side < 0 and unfavorable >= q["stop"]):
                px, why = q["stop"], "stop"
            elif (side > 0 and favorable >= q["target"]) or (side < 0 and favorable <= q["target"]):
                px, why = q["target"], "target"
            elif (ts - q["ts_entry"]) // 60_000 >= p.max_hold_min:
                px, why = cl, "timeout"
            else:
                continue
            qty = q["qty"]
            pnl = (px - q["entry"]) * qty * side - (px + q["entry"]) * qty * p.fee
            equity += pnl
            trades.append({"symbol": sym, "side": side, "entry_ts": q["ts_entry"], "exit_ts": ts,
                           "entry": q["entry"], "exit": px, "qty": qty, "pnl": pnl, "why": why,
                           "hold_min": (ts - q["ts_entry"]) // 60_000})
            del pos[sym]
        peak = max(peak, equity)
        mdd = max(mdd, (peak - equity) / peak)
        eq_curve.append((ts, equity))

        if equity <= 0 or len(pos) >= p.max_pos:
            continue
        for sym in syms:
            a = assets[sym]
            j = int(np.searchsorted(a["ts"], ts))
            lb = p.lookback
            if j <= lb + 60 or j >= a["n"] or int(a["ts"][j]) != ts:
                continue
            c = float(a["c"][j])
            hi_b = float(np.max(a["h"][j - lb:j]))
            lo_b = float(np.min(a["l"][j - lb:j]))
            vol = float(a["v"][j])
            vol_avg = float(a["vol20"][j - 1])
            if vol_avg <= 0 or vol > vol_avg * p.vol_mult:
                continue
            box_range = (hi_b - lo_b) / lo_b
            if box_range > p.box_max:
                continue
            ret60 = c / float(a["c"][j - 60]) - 1
            if abs(ret60) > p.trend_max:
                continue
            pos_in_box = (c - lo_b) / max(hi_b - lo_b, 1e-9)
            side = 0
            if pos_in_box <= p.entry_lo and not p.only_long:
                side = 1
            elif pos_in_box >= p.entry_hi and not p.only_long:
                side = -1
            elif pos_in_box <= p.entry_lo and p.only_long:
                side = 1
            if side == 0:
                continue
            atr_v = float(a["atr"][j])
            stop_dist = max(atr_v * p.stop_atr, c * p.stop_min)
            stop_dist = min(stop_dist, c * p.stop_max)
            stop = c - stop_dist if side > 0 else c + stop_dist
            target = c + p.tp_r * stop_dist * side
            margin = equity / p.parts
            qty = margin * p.leverage / c
            pos[sym] = {"side": side, "i_entry": i, "ts_entry": ts, "entry": c,
                        "stop": stop, "target": target, "qty": qty}
            break

    for sym, q in pos.items():
        a = assets[sym]
        c = float(a["c"][-1])
        side = q["side"]
        pnl = (c - q["entry"]) * q["qty"] * side - (c + q["entry"]) * q["qty"] * p.fee
        equity += pnl
        trades.append({"symbol": sym, "side": side, "entry_ts": q["ts_entry"], "exit_ts": int(a["ts"][-1]),
                       "entry": q["entry"], "exit": c, "qty": q["qty"], "pnl": pnl, "why": "eod",
                       "hold_min": (int(a["ts"][-1]) - q["ts_entry"]) // 60_000})
    return trades, eq_curve, equity, mdd


def stats(trades, eq_curve, equity, mdd, capital):
    n = len(trades)
    if n == 0:
        return {"trades": 0}
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    return {"trades": n, "win_rate": len(wins) / n,
            "payoff": (np.mean(wins) / abs(np.mean(losses))) if wins and losses else 0,
            "pf": gw / gl if gl else 0, "equity": equity, "mdd": mdd,
            "avg_hold": np.mean([t["hold_min"] for t in trades])}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--start", default="2022-05-24")
    p.add_argument("--end", default="2022-05-31")
    p.add_argument("--vol-mult", type=float, default=1.0)
    p.add_argument("--box-max", type=float, default=0.10)
    p.add_argument("--stop-atr", type=float, default=1.5)
    p.add_argument("--tp-r", type=float, default=2.0)
    p.add_argument("--max-hold-min", type=int, default=30)
    p.add_argument("--leverage", type=float, default=20.0)
    p.add_argument("--parts", type=int, default=1)
    p.add_argument("--out", default="")
    args = p.parse_args()

    assets = {}
    for sym in PAIRS:
        d = load_1m(sym)
        if d is None:
            continue
        ts, o, h, l, c, v, qv = d
        assets[sym] = {"ts": ts, "o": o, "h": h, "l": l, "c": c, "v": v, "qv": qv, "n": len(ts),
                       "vol20": rolling_mean(v, 20), "atr": atr(h, l, c, 14), "e20": ema(c, 20)}
    if not assets:
        raise SystemExit("无 1m 数据，先运行 python fetch_probe_1m.py")
    p = Params(vol_mult=args.vol_mult, box_max=args.box_max, stop_atr=args.stop_atr,
               tp_r=args.tp_r, max_hold_min=args.max_hold_min, leverage=args.leverage, parts=args.parts)
    s = int(datetime.strptime(args.start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
    e = int(datetime.strptime(args.end, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
    tr, eq, fin, mdd = run(assets, p, s, e)
    st = stats(tr, eq, fin, mdd, p.capital)
    print(f"标的 {len(assets)} | {args.start} ~ {args.end} | {p.capital:.0f}U {p.leverage:.0f}x")
    if st["trades"] == 0:
        print("无交易")
        return
    print(f"笔数 {st['trades']}  胜率 {st['win_rate']:.1%}  盈亏比 {st['payoff']:.2f}  "
          f"PF {st['pf']:.2f}  期末 {fin:.1f}U  回撤 {mdd:.1%}  平均持仓 {st['avg_hold']:.1f} 分钟")
    if args.out:
        import csv
        with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["symbol", "side", "entry_ts", "exit_ts", "entry",
                                              "exit", "qty", "pnl", "why", "hold_min"])
            w.writeheader()
            w.writerows(tr)


if __name__ == "__main__":
    main()
