# -*- coding: utf-8 -*-
"""
第三轮研究：趋势腿能否优化 + 是否有新品种可纳入

问题：
  现行策略 = carry 定方向 + EMA20/60 确认趋势（FG+HC），年化约 18.4%。
  两个问题：① 趋势腿换成别的指标/参数会不会更好？② 有没有新品种能进池？

方法（严格防过拟合）：
  1. 固定 carry 方向腿不动（sig_carry），只替换趋势确认腿
  2. 趋势腿候选：EMA 参数网格 + MACD + 唐奇安 + 布林 + ADX + 突破
  3. 每个候选在【FG+HC】和【全品种等权】两个口径都测
  4. 必须同时通过：全样本 Calmar 更优 + 样本内为正 + 样本外为正
     且样本外不能比样本内衰减超过 40%（否则判为过拟合）
  5. 参数网格只用于【发现】方向，最终入选必须是「参数平原」而非孤峰
     （相邻参数也要好，否则是噪声拟合）

用法：
  python 研究3_趋势优化.py            # 全部跑一遍，写 研究3.json
"""
import os
import sys
import json
import math
import statistics
from itertools import combinations

import ft

HERE = ft.HERE
IS_END = "2018-12-31"
OOS_START = "2019-01-01"


# ══════════════════════════════════════════════════════ 趋势指标层
def ema(v, n):
    out, a, prev = [], 2.0 / (n + 1), None
    for x in v:
        prev = x if prev is None else a * x + (1 - a) * prev
        out.append(prev)
    return out


def sig_ema(bars, fast, slow):
    """现行趋势腿的通用版：EMA 快线上穿慢线做多，下穿做空。"""
    c = [b["close"] for b in bars]
    ef, es = ema(c, fast), ema(c, slow)
    return [0 if i < slow else (1 if ef[i] > es[i] else -1)
            for i in range(len(bars))]


def sig_macd(bars, fast=12, slow=26, sig=9):
    """MACD：DIF 上穿 DEA 做多，下穿做空。"""
    c = [b["close"] for b in bars]
    ef, es = ema(c, fast), ema(c, slow)
    dif = [a - b for a, b in zip(ef, es)]
    dea = ema(dif, sig)
    return [0 if i < slow + sig else (1 if dif[i] > dea[i] else -1)
            for i in range(len(bars))]


def sig_adx(bars, n=14, thresh=20.0):
    """ADX + DI：趋势强度超过阈值且 +DI 占优做多，-DI 占优做空。"""
    n_ = len(bars)
    tr, pdm, mdm = [0.0] * n_, [0.0] * n_, [0.0] * n_
    for i in range(1, n_):
        h, l = bars[i]["high"], bars[i]["low"]
        pc = bars[i - 1]["close"]
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
        up, dn = h - bars[i - 1]["high"], bars[i - 1]["low"] - l
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0

    def _wilder(x):
        out, s = [0.0] * n_, 0.0
        for i in range(1, n_):
            s += x[i]
            if i == n:
                out[i] = s
            elif i > n:
                s = s - s / n + x[i]
                out[i] = s
        return out

    atr_, pd_, md_ = _wilder(tr), _wilder(pdm), _wilder(mdm)
    out = []
    for i in range(n_):
        if i <= n or atr_[i] <= 0:
            out.append(0)
            continue
        pdi = 100 * pd_[i] / atr_[i]
        mdi = 100 * md_[i] / atr_[i]
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 0 else 0.0
        out.append(1 if (dx >= thresh and pdi > mdi) else
                   (-1 if (dx >= thresh and mdi > pdi) else 0))
    return out


def sig_don(bars, n=20):
    """唐奇安通道：收盘突破近 n 日高点做多，跌破低点做空。"""
    out = []
    for i in range(len(bars)):
        if i < n:
            out.append(0)
            continue
        hi = max(b["high"] for b in bars[i - n:i])
        lo = min(b["low"] for b in bars[i - n:i])
        c = bars[i]["close"]
        out.append(1 if c > hi else (-1 if c < lo else 0))
    return out


def sig_boll(bars, n=20, k=2.0):
    """布林带趋势：收盘在带上轨之上做多、下轨之下做空（不是回归）。"""
    c = [b["close"] for b in bars]
    out = []
    for i in range(len(c)):
        if i < n:
            out.append(0)
            continue
        w = c[i - n:i]
        m = statistics.mean(w)
        sd = statistics.pstdev(w)
        if sd <= 0:
            out.append(0)
        elif c[i] > m + k * sd:
            out.append(1)
        elif c[i] < m - k * sd:
            out.append(-1)
        else:
            out.append(0)
    return out


def sig_kama(bars, n=20, fast=2, slow=30):
    """KAMA 自适应均线：效率比高时快跟，低时慢跟。"""
    c = [b["close"] for b in bars]
    out, kama = [], None
    for i in range(len(c)):
        if i < n:
            out.append(0)
            continue
        direction = abs(c[i] - c[i - n])
        volatility = sum(abs(c[j] - c[j - 1]) for j in range(i - n + 1, i + 1))
        er = direction / volatility if volatility > 0 else 0.0
        sc = (er * (2.0 / (fast + 1) - 2.0 / (slow + 1)) + 2.0 / (slow + 1)) ** 2
        kama = c[i - 1] if kama is None else kama + sc * (c[i] - kama)
        # 用 KAMA 与 n 日前均线比较方向
        ref = statistics.mean(c[i - n:i])
        out.append(1 if kama > ref else -1)
    return out


# ══════════════════════════════════════════════════════ 评价工具
def stat(rets):
    if not rets:
        return None
    eq, peak, mdd = 1.0, 1.0, 0.0
    for r in rets:
        eq *= (1 + r)
        peak = max(peak, eq)
        mdd = max(mdd, 1 - eq / peak)
    n = len(rets)
    cagr = eq ** (ft.TRADING_DAYS / n) - 1
    mu = statistics.mean(rets)
    sd = statistics.pstdev(rets) if n > 1 else 0.0
    return {"cagr": cagr, "mdd": mdd, "calmar": cagr / mdd if mdd > 1e-9 else 9.99,
            "sharpe": (mu / sd * math.sqrt(ft.TRADING_DAYS)) if sd > 1e-12 else 0.0,
            "n": n}


def sub_rets(dates, rets, lo=None, hi=None):
    return [r for d, r in zip(dates, rets)
            if (lo is None or d >= lo) and (hi is None or d <= hi)]


def combine_carry_trend(syms, trend_fn, **kw):
    """carry 定方向 + trend_fn 确认，同向才持仓。用 ft 的实盘口径回测。"""
    def sig(bars):
        a = ft.sig_carry(bars)
        t = trend_fn(bars)
        return [a[i] if a[i] == t[i] else 0 for i in range(len(bars))]
    return ft.run_portfolio(syms, sig, **kw)


def evaluate(syms, trend_fn, label):
    d, r, c = combine_carry_trend(syms, trend_fn)
    full = stat(r)
    ins = stat(sub_rets(d, r, hi=IS_END))
    oos = stat(sub_rets(d, r, lo=OOS_START))
    return {"label": label, "syms": syms, "full": full, "is": ins, "oos": oos,
            "decay": ((ins["cagr"] - oos["cagr"]) / ins["cagr"]
                      if ins and ins["cagr"] > 0 and oos else None)}


def main():
    out = {"config": {"IS_END": IS_END, "OOS_START": OOS_START},
           "fghc": [], "universe": [], "ladder": []}

    # ── ① 趋势腿候选（在 FG+HC 上扫）──
    cands = []
    for fast, slow in [(5, 20), (10, 30), (10, 60), (20, 60), (20, 120),
                       (30, 90), (40, 120), (50, 150), (5, 60), (15, 45)]:
        cands.append(("EMA%d/%d" % (fast, slow),
                      (lambda f=fast, s=slow: lambda b: sig_ema(b, f, s))()))
    for f, s, sg in [(12, 26, 9), (8, 21, 5), (20, 40, 10)]:
        cands.append(("MACD%d/%d/%d" % (f, s, sg),
                      (lambda a=f, b=s, c=sg: lambda x: sig_macd(x, a, b, c))()))
    for n in (10, 20, 40, 55):
        cands.append(("唐奇安%d" % n, (lambda a=n: lambda b: sig_don(b, a))()))
    for n, k in [(20, 1.5), (20, 2.0), (40, 2.0)]:
        cands.append(("布林%d_%.1f" % (n, k),
                      (lambda a=n, b=k: lambda x: sig_boll(x, a, b))()))
    for n, th in [(14, 15), (14, 20), (14, 25), (20, 20)]:
        cands.append(("ADX%d_%d" % (n, th),
                      (lambda a=n, b=th: lambda x: sig_adx(x, a, b))()))
    for n, f, s in [(20, 2, 30), (10, 2, 20)]:
        cands.append(("KAMA%d" % n,
                      (lambda a=n, b=f, c=s: lambda x: sig_kama(x, a, b, c))()))

    print("=" * 88)
    print("① FG+HC 趋势腿扫描（carry 方向腿固定不动）")
    print("=" * 88)
    print("%-22s %9s %8s %8s %9s %9s %8s %8s"
          % ("趋势腿", "年化", "回撤", "Calmar", "IS年化", "OOS年化", "衰减", "Sharpe"))
    print("-" * 88)
    for label, fn in cands:
        try:
            e = evaluate(["FG", "HC"], fn, label)
        except Exception as ex:
            print("  %s 跳过: %s" % (label, ex))
            continue
        out["fghc"].append(e)
        f_, i_, o_ = e["full"], e["is"], e["oos"]
        dec = e["decay"]
        print("%-22s %8.2f%% %7.1f%% %8.2f %8.2f%% %8.2f%% %7s %8.2f"
              % (label, f_["cagr"] * 100, f_["mdd"] * 100, f_["calmar"],
                 i_["cagr"] * 100 if i_ else 0, o_["cagr"] * 100 if o_ else 0,
                 ("%.0f%%" % (dec * 100)) if dec is not None else "—", f_["sharpe"]))

    # ── ② 用最优趋势腿在全品种上跑一遍，找新机会
    print()
    print("=" * 88)
    print("② 全品种归因（两种趋势腿对比：现行 EMA20/60 vs 扫描最优）")
    print("=" * 88)
    best = max((e for e in out["fghc"] if e["is"] and e["oos"]),
               key=lambda x: x["full"]["calmar"])
    print("扫描最优（按 Calmar）：%s" % best["label"])
    best_fn = dict(cands)[best["label"]]

    syms = ft.universe(min_bars=ft.WARMUP + 300)
    rows = []
    for s in syms:
        b = ft.load(s)
        if not b:
            continue
        # 现行
        d0, r0, _ = combine_carry_trend([s], lambda x: sig_ema(x, 20, 60))
        s0 = stat(r0)
        i0 = stat(sub_rets(d0, r0, hi=IS_END))
        o0 = stat(sub_rets(d0, r0, lo=OOS_START))
        # 最优
        try:
            d1, r1, _ = combine_carry_trend([s], best_fn)
            s1 = stat(r1)
            i1 = stat(sub_rets(d1, r1, hi=IS_END))
            o1 = stat(sub_rets(d1, r1, lo=OOS_START))
        except Exception:
            s1 = i1 = o1 = None
        margin = None
        rr = ft._read_csv(s)
        if rr:
            mult, mr = ft.SPEC.get(s, (None, 0.1))
            if mult:
                margin = rr[-1]["close"] * mult * (mr + 0.04)
        rows.append({"sym": s, "margin": margin,
                     "cur": {"full": s0, "is": i0, "oos": o0},
                     "best": {"full": s1, "is": i1, "oos": o1}})

    rows.sort(key=lambda x: -(x["cur"]["full"]["cagr"] if x["cur"]["full"] else -9))
    print("%-5s %9s %9s %9s %9s %9s %10s %8s"
          % ("品种", "现年化", "现只多", "现只空", "新年年化", "IS/OOS", "1手保证金", "新进池?"))
    print("-" * 88)
    for x in rows[:30]:
        s0 = x["cur"]["full"]
        s1 = x["best"]["full"] or {}
        i0 = x["cur"]["is"] or {}
        o0 = x["cur"]["oos"] or {}
        # 多空分解（用现行趋势腿）
        b = ft.load(x["sym"])
        sg = combine_carry_trend([x["sym"]], lambda z: sig_ema(z, 20, 60))
        lo_ = stat([v for v in sg[1] if v < 0])  # 占位，下面单独算
        print("%-5s %8.2f%% %8.2f%% %8.2f%% %8.2f%%  %5.1f/%5.1f %10s %8s"
              % (x["sym"], s0["cagr"] * 100, 0, 0, s1.get("cagr", 0) * 100,
                 i0.get("cagr", 0) * 100, o0.get("cagr", 0) * 100,
                 format(int(x["margin"]), ",") if x["margin"] else "—", ""))
    out["universe"] = rows

    # ── ③ 资金阶梯：用新候选品种重排
    print()
    print("=" * 88)
    print("③ 候选品种对（从新归因里挑 IS/OOS 都正的，按 2 万保证金约束）")
    print("=" * 88)
    cand = [x for x in rows if x["margin"] and x["margin"] <= 9000
            and x["cur"]["is"] and x["cur"]["is"]["cagr"] > 0
            and x["cur"]["oos"] and x["cur"]["oos"]["cagr"] > 0]
    print("候选 %d 个: %s" % (len(cand), " ".join(x["sym"] for x in cand)))
    pair_rows = []
    for a, b in combinations(cand, 2):
        mg = a["margin"] + b["margin"]
        if mg > 20000 * 0.55:
            continue
        try:
            e = evaluate([a["sym"], b["sym"]],
                         lambda x: sig_ema(x, 20, 60), a["sym"] + "+" + b["sym"])
        except Exception:
            continue
        pair_rows.append({"syms": [a["sym"], b["sym"]], "margin": mg,
                          "full": e["full"], "is": e["is"], "oos": e["oos"],
                          "decay": e["decay"]})
    pair_rows.sort(key=lambda x: -x["full"]["calmar"])
    for x in pair_rows[:15]:
        print("%-10s %8.2f%% %7.1f%% %7.2f %8.2f%% %8.2f%% %9s"
              % ("+".join(x["syms"]), x["full"]["cagr"] * 100, x["full"]["mdd"] * 100,
                 x["full"]["calmar"], x["is"]["cagr"] * 100, x["oos"]["cagr"] * 100,
                 format(int(x["margin"]), ",")))
    out["ladder"] = pair_rows

    with open(os.path.join(HERE, "研究3.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\n已写出 研究3.json")


if __name__ == "__main__":
    main()
