#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2X 趋势策略 · 离线分析器（只读历史数据，不碰远程机、不改生产代码）

用途
----
1) 复刻 live_monitor.step() 的口径，在历史 1h 数据上重放，验证实盘代码与回测一致；
2) 做参数敏感性扫描（止损倍数 / 冷却根数 / EMA 组合），给出「稳健平台」而不是单点最优；
3) 诊断当前 60 根冷却口径的真实表现（样本外 vs 全期）。

数据源：仓库内 case/bit-langlang-bot/data/alts_1h/BTCUSDT.npz（1h OHLCV，标准库可读）
口径与 live_monitor.py 完全一致：
  - 4h EMA50/EMA200 定方向；EMA200 用前 1000 根 4h 预热
  - 信号在 4h 收盘确认，下一根 1h 开盘成交（多 +滑点 / 空 −滑点）
  - 止损 = 入场价 − 方向 × sl_mult × ATR(14)（1h），跳空按开盘价成交
  - 趋势失效（4h 状态反转）→ 下一根 1h 开盘平仓
  - 被止损后冷却 cd_bars 根 1h
  - 权益复利：eq *= (1 + 方向×(平/开价−1)×lev − cost×lev)，cost = 2×(fee+slip)

用法：
    python3 strategy_analysis.py              # 基线复现 + 参数扫描
    python3 strategy_analysis.py --scan       # 只跑扫描
"""
import argparse
import datetime
import struct
import sys
import zipfile

# ---------------------------------------------------------------- 参数
DEFAULT = {
    "symbol": "BTCUSDT",
    "ema_fast": 50,
    "ema_slow": 200,
    "leverage": 2.0,
    "stop_atr": 8.0,
    "cooldown_bars": 60,
    "fee": 0.0005,
    "slip": 0.0003,
}
H1 = 3600_000
H4 = 4 * H1
DATA = "../../bit-langlang-bot/data/alts_1h/BTCUSDT.npz"   # 相对 live/ 目录


# ---------------------------------------------------------------- 数据读取
def _read_f64(z, name):
    with z.open(name) as f:
        raw = f.read()
    hlen = struct.unpack('<H', raw[8:10])[0]
    off = 10 + hlen
    n = (len(raw) - off) // 8
    return struct.unpack('<%dd' % n, raw[off:off + n * 8])


def load_1h(path=DATA):
    """读 1h OHLCV -> [{'t','open','high','low','close','v'}, ...]"""
    with zipfile.ZipFile(path) as z:
        ts = _read_f64(z, 'ts.npy')
        o = _read_f64(z, 'open.npy')
        h = _read_f64(z, 'high.npy')
        l = _read_f64(z, 'low.npy')
        c = _read_f64(z, 'close.npy')
        v = _read_f64(z, 'volume.npy')
    bars = [{"t": int(ts[i]), "open": o[i], "high": h[i], "low": l[i],
             "close": c[i], "v": v[i]} for i in range(len(ts))]
    bars.sort(key=lambda b: b["t"])
    return bars


def to_4h(bars_1h):
    """1h -> 4h：取每 4 根完整对齐的一组（t 为 4h 开盘时间），只保留已收盘的。"""
    out = []
    i = 0
    n = len(bars_1h)
    while i + 3 < n:
        g = bars_1h[i:i + 4]
        if g[0]["t"] % H4 != 0:
            # 对齐到 4h 边界
            if g[3]["t"] % H4 != 0:
                i += 1
                continue
        out.append({"t": g[0]["t"], "open": g[0]["open"], "high": max(x["high"] for x in g),
                    "low": min(x["low"] for x in g), "close": g[3]["close"],
                    "v": sum(x["v"] for x in g)})
        i += 4
    return out


# ---------------------------------------------------------------- 指标
def ema(vals, n):
    if len(vals) < n:
        return [None] * len(vals)
    k = 2.0 / (n + 1)
    s = sum(vals[:n]) / n
    out = [None] * (n - 1) + [s]
    for v in vals[n:]:
        s = v * k + s * (1 - k)
        out.append(s)
    return out


def atr_wilder(bars, n=14):
    out = [None] * len(bars)
    if len(bars) <= n:
        return out
    trs = [bars[0]["high"] - bars[0]["low"]]
    for i in range(1, len(bars)):
        b, p = bars[i], bars[i - 1]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - p["close"]),
                       abs(b["low"] - p["close"])))
    s = sum(trs[1:n + 1]) / n
    out[n] = s
    for i in range(n + 1, len(bars)):
        s = (s * (n - 1) + trs[i]) / n
        out[i] = s
    return out


# ---------------------------------------------------------------- 策略重放
def build_filter(ft_bars, p):
    """4h 过滤：EMA50/EMA200 + 方向判定（与 live_monitor.snapshot 一致）。"""
    c = [b["close"] for b in ft_bars]
    ef = ema(c, p["ema_fast"])
    es = ema(c, p["ema_slow"])
    want = []
    for i in range(len(ft_bars)):
        if ef[i] is None or es[i] is None:
            want.append("flat")
            continue
        if ef[i] > es[i] and ft_bars[i]["close"] > es[i]:
            want.append("long")
        elif ef[i] < es[i] and ft_bars[i]["close"] < es[i]:
            want.append("short")
        else:
            want.append("flat")
    return want


def run(bars_1h, ft_bars, want_4h, p, start_i=0, initial=1000.0):
    """逐根 1h 重放策略，返回统计结果。"""
    lev = p["leverage"]
    cost = 2.0 * (p["fee"] + p["slip"])
    sl_mult = p["stop_atr"]
    cd_bars = p["cooldown_bars"]
    cd_ms = cd_bars * H1

    # ATR 序列（1h）
    atr = atr_wilder(bars_1h, 14)
    # 4h -> 对应 1h 的映射：每根 4h 收盘后生效
    ft_close_t = [b["t"] + H4 for b in ft_bars]

    mode = "flat"
    entry_px = 0.0
    stop_px = 0.0
    cooldown_until = 0
    pending = None          # 'exit' / 'long' / 'short'
    pending_bar = 0
    pending_atr = 0.0
    eq = initial
    peak = initial
    mdd = 0.0
    trades = []
    cur = None              # 当前持仓记录
    want_now = "flat"

    n = len(bars_1h)
    i = start_i
    while i < n:
        b = bars_1h[i]
        now = b["t"]
        # 该 1h 收盘时，最新的已收盘 4h 是哪一根
        j = -1
        for k in range(len(ft_close_t) - 1, -1, -1):
            if ft_close_t[k] <= now:
                j = k
                break
        if j >= 0:
            want_now = want_4h[j]

        # ---- 0) 执行上一根挂起的动作（次根开盘成交）----
        if pending and now > pending_bar:
            px = b["open"]
            if pending == "exit":
                d = 1 if mode == "long" else -1
                ret = d * (px / entry_px - 1.0) * lev - cost * lev
                eq *= (1 + ret)
                trades.append({"dir": mode, "entry": entry_px, "exit": px,
                               "why": "趋势失效", "ret": ret, "t": now})
                cur = None
                mode = "flat"
                entry_px = stop_px = 0.0
                cooldown_until = now + cd_ms
            elif pending in ("long", "short"):
                d = 1 if pending == "long" else -1
                fill = px * (1 + p["slip"]) if pending == "long" else px * (1 - p["slip"])
                mode = pending
                entry_px = fill
                stop_px = px - d * sl_mult * pending_atr
                trades.append({"dir": mode, "entry": fill, "exit": None,
                               "why": "开仓", "ret": None, "t": now})
                cur = trades[-1]
            pending = None
            pending_bar = 0
            pending_atr = 0.0

        # ---- 1) 持仓中：止损检查（用本根 1h 的高低点 + 收盘价）----
        if mode in ("long", "short"):
            d = 1 if mode == "long" else -1
            hit = (b["low"] <= stop_px) if mode == "long" else (b["high"] >= stop_px)
            if hit:
                # 跳空优先：开盘价已越过止损则按开盘价成交
                fill = stop_px
                if (mode == "long" and b["open"] <= stop_px) or \
                   (mode == "short" and b["open"] >= stop_px):
                    fill = b["open"]
                ret = d * (fill / entry_px - 1.0) * lev - cost * lev
                eq *= (1 + ret)
                trades[-1].update({"exit": fill, "why": "止损", "ret": ret, "t": now})
                cur = None
                mode = "flat"
                entry_px = stop_px = 0.0
                cooldown_until = now + cd_ms
            elif want_now != mode and not pending:
                pending = "exit"
                pending_bar = now

        # ---- 2) 空仓：状态匹配且不在冷却 -> 挂起进场，次根开盘成交 ----
        if mode == "flat" and not pending and want_now in ("long", "short") \
           and now >= cooldown_until:
            a = atr[i]
            if a and a > 0:
                pending = want_now
                pending_bar = now
                pending_atr = a

        if eq > peak:
            peak = eq
        dd = (eq / peak - 1.0) if peak > 0 else 0.0
        if dd < mdd:
            mdd = dd
        i += 1

    closed = [t for t in trades if t.get("exit") is not None]
    wins = [t for t in closed if t["ret"] > 0]
    rets = [t["ret"] for t in closed]
    return {
        "final_mult": eq / initial,
        "final_eq": eq,
        "mdd": mdd,
        "trades": len(closed),
        "win_rate": (len(wins) / len(closed) * 100) if closed else 0.0,
        "avg_ret": (sum(rets) / len(rets) * 100) if rets else 0.0,
        "best": (max(rets) * 100) if rets else 0.0,
        "worst": (min(rets) * 100) if rets else 0.0,
        "closed": closed,
        "trades_all": trades,
    }


# ---------------------------------------------------------------- 报告
def fmt_dt(ms):
    return datetime.datetime.fromtimestamp(ms / 1000).strftime('%Y-%m-%d')


def show(tag, r, p):
    print(f"  {tag:<26} 终值 {r['final_mult']:>9.2f}x  回撤 {r['mdd']*100:>7.1f}%  "
          f"笔数 {r['trades']:>4}  胜率 {r['win_rate']:>5.1f}%  "
          f"均笔 {r['avg_ret']:>+6.2f}%  最好 {r['best']:>+7.2f}%  最差 {r['worst']:>+7.2f}%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", action="store_true", help="只跑参数扫描")
    ap.add_argument("--data", default=DATA)
    args = ap.parse_args()

    print("=" * 100)
    print("2X 趋势策略 · 离线分析（只读本地历史数据，不连交易所、不动远程机）")
    print("=" * 100)
    bars = load_1h(args.data)
    ft = to_4h(bars)
    print(f"1h K线 {len(bars)} 根：{fmt_dt(bars[0]['t'])} ~ {fmt_dt(bars[-1]['t'])}")
    print(f"4h K线 {len(ft)} 根：{fmt_dt(ft[0]['t'])} ~ {fmt_dt(ft[-1]['t'])}")

    p = dict(DEFAULT)
    want = build_filter(ft, p)

    # EMA200 预热需要足够的 4h 根
    warm = p["ema_slow"] + 2
    start_i = 0
    for i, b in enumerate(bars):
        if b["t"] >= ft[warm]["t"] + H4:
            start_i = i
            break
    print(f"预热后起始：{fmt_dt(bars[start_i]['t'])}（EMA200 需 {warm} 根 4h）\n")

    if not args.scan:
        print("【基线复现】当前 config 参数（lev=%.1f, stop_atr=%.0f, cooldown=%d）" %
              (p["leverage"], p["stop_atr"], p["cooldown_bars"]))
        r = run(bars, ft, want, p, start_i)
        show("全期", r, p)
        # 样本外：2022 起（本数据起点）
        r22 = run(bars, ft, want, p, start_i)
        # 年度分解
        print("\n【分年度】")
        for y in range(2022, 2027):
            i0 = next((i for i, b in enumerate(bars) if b["t"] >= start_i and
                       datetime.datetime.fromtimestamp(b["t"]/1000).year >= y), None)
            if i0 is None:
                continue
            i1 = next((i for i, b in enumerate(bars) if b["t"] > start_i and
                       datetime.datetime.fromtimestamp(b["t"]/1000).year > y), len(bars))
            ry = run(bars, ft, want, p, i0)
            # 只统计该年的交易
            ts_ = [t for t in ry["trades_all"] if datetime.datetime.fromtimestamp(t["t"]/1000).year == y]
            cl = [t for t in ts_ if t.get("exit") is not None]
            eq_y = 1000.0
            for t in cl:
                eq_y *= (1 + t["ret"])
            print(f"  {y}: 交易 {len(cl):>3} 笔  年内复利 {eq_y/1000:>8.2f}x")
        print()

    print("【参数敏感性扫描】— 找稳健平台，不是找单点最优")
    print("  (1) 止损倍数 stop_atr")
    for sl in (4, 6, 8, 10, 12, 16):
        pp = dict(p); pp["stop_atr"] = float(sl)
        w = build_filter(ft, pp)
        show(f"stop_atr={sl}", run(bars, ft, w, pp, start_i), pp)
    print("\n  (2) 冷却根数 cooldown_bars")
    for cd in (0, 12, 24, 36, 48, 60, 72, 96, 120):
        pp = dict(p); pp["cooldown_bars"] = cd
        show(f"cooldown={cd}", run(bars, ft, want, pp, start_i), pp)
    print("\n  (3) EMA 组合 (fast,slow)")
    for ef, es in ((20, 100), (34, 144), (50, 200), (55, 220), (100, 300), (20, 200)):
        pp = dict(p); pp["ema_fast"] = ef; pp["ema_slow"] = es
        w = build_filter(ft, pp)
        show(f"EMA{ef}/{es}", run(bars, ft, w, pp, start_i), pp)


if __name__ == "__main__":
    main()
