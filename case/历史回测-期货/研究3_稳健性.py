# -*- coding: utf-8 -*-
"""对趋势扫描里的几个「候选赢家」做稳健性拷问，防止把噪声当 alpha。

检验项：
  ① 参数平原：最优参数周围 ±1 步长是否也好？孤峰 = 拟合噪声
  ② 逐年收益：是否靠某一年暴赚撑起来？
  ③ 分块自助：年化为负的概率
  ④ 实盘口径（strategy_top2 的 2 万本金 auto 手数）下的表现
"""
import os
import json
import math
import statistics
import random

import ft
from 研究3_趋势优化 import sig_ema, sig_adx, stat, sub_rets, combine_carry_trend, IS_END, OOS_START

HERE = ft.HERE


def boot(rets, B=800, L=30, seed=7):
    if len(rets) < L * 2:
        return None
    rnd = random.Random(seed)
    blocks = [rets[i:i + L] for i in range(0, len(rets) - L + 1, L)]
    cgs = []
    for _ in range(B):
        s = []
        while len(s) < len(rets):
            s.extend(rnd.choice(blocks))
        s = s[:len(rets)]
        eq = 1.0
        for v in s:
            eq *= (1 + v)
        cgs.append(eq ** (ft.TRADING_DAYS / len(s)) - 1)
    cgs.sort()
    return {"p5": cgs[int(B * .05)], "p50": cgs[B // 2], "p95": cgs[int(B * .95)],
            "neg": sum(1 for x in cgs if x < 0) / B}


def yearly(dates, rets):
    out = {}
    for y in sorted({d[:4] for d in dates}):
        sub = [r for d, r in zip(dates, rets) if d[:4] == y]
        if len(sub) >= 20:
            eq = 1.0
            for r in sub:
                eq *= (1 + r)
            out[y] = eq ** (ft.TRADING_DAYS / len(sub)) - 1
    return out


def main():
    out = {}
    # 扫描里年化最高但衰减大的两个 + 稳健派代表 + 现行
    targets = [
        ("EMA15/45", lambda b: sig_ema(b, 15, 45)),
        ("EMA20/60", lambda b: sig_ema(b, 20, 60)),
        ("EMA50/150", lambda b: sig_ema(b, 50, 150)),
        ("ADX14_15", lambda b: sig_adx(b, 14, 15)),
        ("EMA10/60", lambda b: sig_ema(b, 10, 60)),
    ]

    print("=" * 90)
    print("① 逐年收益（看是否靠单一年暴赚）")
    print("=" * 90)
    years_union = None
    for label, fn in targets:
        d, r, _ = combine_carry_trend(["FG", "HC"], fn)
        yr = yearly(d, r)
        if years_union is None:
            years_union = sorted(yr)
        out[label] = {"yearly": yr}
        neg = [y for y, v in yr.items() if v < 0]
        top = sorted(yr.items(), key=lambda x: -x[1])[:2]
        print("%-12s 负年 %d/%d  最好 %s  最差 %s"
              % (label, len(neg), len(yr),
                 " ".join("%s:%+.0f%%" % (y, v * 100) for y, v in top),
                 " ".join("%s:%+.0f%%" % (y, yr[y] * 100) for y in
                          sorted(yr, key=lambda k: yr[k])[:2])))

    print()
    print("=" * 90)
    print("② 分块自助 90% 区间（800 次，块长 30 日）")
    print("=" * 90)
    for label, fn in targets:
        d, r, _ = combine_carry_trend(["FG", "HC"], fn)
        b = boot(r)
        out[label]["boot"] = b
        if b:
            print("%-12s 区间 [%6.2f%%, %6.2f%%]  中位 %6.2f%%  为负概率 %.1f%%"
                  % (label, b["p5"] * 100, b["p95"] * 100, b["p50"] * 100, b["neg"] * 100))

    print()
    print("=" * 90)
    print("③ 参数平原：EMA 快慢线邻域扫描（look for isolated peaks）")
    print("=" * 90)
    print("%-12s %8s %8s %8s %9s %9s" % ("参数", "年化", "回撤", "Calmar", "IS", "OOS"))
    print("-" * 90)
    grid = []
    for fast in (10, 15, 20, 25, 30, 40):
        for slow in (40, 45, 60, 75, 90, 120):
            if slow <= fast + 10:
                continue
            fn = (lambda f=fast, s=slow: lambda b: sig_ema(b, f, s))()
            d, r, _ = combine_carry_trend(["FG", "HC"], fn)
            s = stat(r)
            i = stat(sub_rets(d, r, hi=IS_END))
            o = stat(sub_rets(d, r, lo=OOS_START))
            grid.append({"fast": fast, "slow": slow, "full": s, "is": i, "oos": o})
            mark = " <<<" if (fast, slow) in ((15, 45), (20, 60)) else ""
            print("EMA%-3d/%-3d   %7.2f%% %7.1f%% %8.2f %8.2f%% %8.2f%%%s"
                  % (fast, slow, s["cagr"] * 100, s["mdd"] * 100, s["calmar"],
                     i["cagr"] * 100, o["cagr"] * 100, mark))
    out["ema_grid"] = grid

    # 平原判定：看 EMA15/45 的 8 邻域平均 Calmar vs 自身
    def calmar_at(f, s):
        x = [g for g in grid if g["fast"] == f and g["slow"] == s]
        return x[0]["full"]["calmar"] if x else None

    for label, f, s in [("EMA15/45", 15, 45), ("EMA20/60", 20, 60)]:
        vals = [calmar_at(f + df, s + ds) for df in (-5, 0, 5) for ds in (-15, 0, 15)]
        vals = [v for v in vals if v is not None]
        center = calmar_at(f, s)
        print()
        print("%s 自身 Calmar %.2f，邻域均值 %.2f，差 %+.2f → %s"
              % (label, center, statistics.mean(vals) if vals else 0,
                 center - statistics.mean(vals) if vals else 0,
                 "孤峰（疑似噪声）" if vals and center - statistics.mean(vals) > 0.08
                 else "处在平原上（稳健）"))
        out[label]["neighborhood"] = {"center": center,
                                      "mean": statistics.mean(vals) if vals else None}

    # ④ 实盘口径测试：把策略接进 strategy_top2 的手数/保证金框架
    print()
    print("=" * 90)
    print("④ 实盘口径（自动手数 + 保证金预算 + 2万本金）")
    print("=" * 90)
    import strategy_top2 as st
    orig = st.VOL_TARGET
    def _with_carry(trend_fn):
        """必须保留 carry 方向过滤 —— 只换趋势腿，不能把方向腿也丢了。"""
        def s(b):
            a = st.sig_carry(b)
            t = trend_fn(b)
            return [a[i] if a[i] == t[i] else 0 for i in range(len(b))]
        return s

    for label, fn in targets:
        st.signal = _with_carry(fn)
        res = st.backtest(verbose=False)
        print("%-12s 年化 %6.2f%%  回撤 %5.1f%%  Calmar %5.2f  Sharpe %5.2f  倍数 %5.2fx"
              % (label, res["cagr"] * 100, res["mdd"] * 100,
                 res["cagr"] / res["mdd"], res["sharpe"], res["mult"]))
        out[label]["live"] = {"cagr": res["cagr"], "mdd": res["mdd"],
                              "calmar": res["cagr"] / res["mdd"],
                              "sharpe": res["sharpe"], "mult": res["mult"]}
    st.VOL_TARGET = orig
    import importlib
    importlib.reload(st)

    with open(os.path.join(HERE, "研究3_稳健性.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\n已写出 研究3_稳健性.json")


if __name__ == "__main__":
    main()
