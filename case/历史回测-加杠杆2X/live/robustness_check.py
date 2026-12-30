#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""样本内外分离 + 稳健性检验：验证扫描里的「好参数」是不是过拟合。

方法
----
1) 样本内(IS) = 2022-01 ~ 2024-06；样本外(OOS) = 2024-07 ~ 2026-12
2) 对每组参数同时报 IS / OOS / 全期，看「IS 最好」是否也 OOS 好
3) 稳健平台判定：参数邻域（±）的 OOS 表现是否都为正
4) 随机起点 bootstrap：同一参数换起始点重放，看结果稳定性

结论口径：只有「邻域稳健 + IS/OOS 同号」才值得考虑；单点尖峰一律视为过拟合。

用法：
    python3 robustness_check.py            # 主检验
    python3 robustness_check.py --boot 20  # 加 bootstrap
"""
import argparse
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import strategy_analysis as SA   # noqa: E402

IS_END = SA.datetime.datetime(2024, 7, 1)
OOS_START = IS_END


def run_split(bars, ft, want, p, i_is, i_oos):
    """返回 (IS结果, OOS结果) —— 两段独立复利。"""
    r_is = SA.run(bars, ft, want, p, i_is)
    r_oos = SA.run(bars, ft, want, p, i_oos)
    return r_is, r_oos


def idx_at_or_after(bars, dt):
    for i, b in enumerate(bars):
        if datetime.datetime.fromtimestamp(b["t"] / 1000) >= dt:
            return i
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--boot", type=int, default=0, help="bootstrap 次数")
    args = ap.parse_args()

    bars = SA.load_1h()
    ft = SA.to_4h(bars)

    p0 = dict(SA.DEFAULT)
    warm = p0["ema_slow"] + 2
    i_is = next(i for i, b in enumerate(bars)
                if b["t"] >= ft[warm]["t"] + SA.H4)
    i_oos = idx_at_or_after(bars, OOS_START)
    print("=" * 104)
    print("样本内外分离检验   IS: 2022-01 ~ 2024-06   OOS: 2024-07 ~ 2026-12")
    print("=" * 104)

    def want_for(p):
        return SA.build_filter(ft, p)

    def line(tag, r_is, r_oos):
        print(f"  {tag:<22} IS {r_is['final_mult']:>7.2f}x (回撤{r_is['mdd']*100:>5.1f}%) "
              f"| OOS {r_oos['final_mult']:>6.2f}x (回撤{r_oos['mdd']*100:>5.1f}%) "
              f"| 全期 {(r_is['final_mult']*r_oos['final_mult']):>7.2f}x "
              f"| 笔 {r_is['trades']:>3}/{r_oos['trades']:>3}")

    print("\n【A】EMA 组合（当前 50/200 为基线）")
    combos = [(20, 100), (34, 144), (50, 200), (55, 220), (100, 300), (20, 200),
              (30, 120), (40, 160), (45, 180), (60, 240), (70, 280), (34, 200),
              (50, 220), (21, 110), (25, 125), (55, 200)]
    rows_a = []
    for ef, es in combos:
        p = dict(p0); p["ema_fast"] = ef; p["ema_slow"] = es
        if es + 2 > len(ft) // 4:
            continue
        w = want_for(p)
        r_is, r_oos = run_split(bars, ft, w, p, i_is, i_oos)
        line(f"EMA{ef}/{es}", r_is, r_oos)
        rows_a.append(((ef, es), r_is, r_oos))

    print("\n【B】止损倍数（在 EMA50/200 上）")
    for sl in (4, 6, 7, 8, 9, 10, 12, 16):
        p = dict(p0); p["stop_atr"] = float(sl)
        w = want_for(p)
        r_is, r_oos = run_split(bars, ft, w, p, i_is, i_oos)
        line(f"stop_atr={sl}", r_is, r_oos)

    print("\n【C】冷却根数（在 EMA50/200 上）")
    for cd in (0, 12, 24, 36, 48, 60, 72, 84, 96):
        p = dict(p0); p["cooldown_bars"] = cd
        w = want_for(p)
        r_is, r_oos = run_split(bars, ft, w, p, i_is, i_oos)
        line(f"cooldown={cd}", r_is, r_oos)

    print("\n【D】杠杆倍数（在 EMA50/200, stop8, cd60 上；注意爆仓与回撤放大）")
    for lev in (1.0, 1.5, 2.0, 2.5, 3.0):
        p = dict(p0); p["leverage"] = lev
        w = want_for(p)
        r_is, r_oos = run_split(bars, ft, w, p, i_is, i_oos)
        line(f"lev={lev:g}x", r_is, r_oos)

    print("\n【E】候选组合联合检验（当前基线 vs 候选）")
    cands = [
        ("基线 50/200 s8 c60", dict(p0)),
        ("34/144 s8 c60", dict(p0, ema_fast=34, ema_slow=144)),
        ("34/144 s8 c72", dict(p0, ema_fast=34, ema_slow=144, cooldown_bars=72)),
        ("55/220 s8 c60", dict(p0, ema_fast=55, ema_slow=220)),
        ("55/220 s6 c72", dict(p0, ema_fast=55, ema_slow=220, stop_atr=6.0, cooldown_bars=72)),
        ("34/144 s6 c72", dict(p0, ema_fast=34, ema_slow=144, stop_atr=6.0, cooldown_bars=72)),
        ("34/144 s10 c48", dict(p0, ema_fast=34, ema_slow=144, stop_atr=10.0, cooldown_bars=48)),
        ("40/160 s8 c60", dict(p0, ema_fast=40, ema_slow=160)),
        ("50/200 s8 c72", dict(p0, cooldown_bars=72)),
    ]
    for tag, p in cands:
        w = want_for(p)
        r_is, r_oos = run_split(bars, ft, w, p, i_is, i_oos)
        line(tag, r_is, r_oos)

    if args.boot:
        print(f"\n【F】bootstrap（{args.boot} 次随机起点，检验参数稳定性）")
        import random
        random.seed(7)
        for tag, p in [("基线 50/200", p0),
                       ("34/144", dict(p0, ema_fast=34, ema_slow=144)),
                       ("55/220", dict(p0, ema_fast=55, ema_slow=220))]:
            w = want_for(p)
            vals = []
            for _ in range(args.boot):
                off = random.randint(0, 3000)
                j = i_is + off
                if j >= len(bars) - 100:
                    continue
                r = SA.run(bars, ft, w, p, j)
                vals.append(r["final_mult"])
            vals.sort()
            if vals:
                print(f"  {tag:<16} 中位 {vals[len(vals)//2]:>6.2f}x  "
                      f"最差 {vals[0]:>6.2f}x  最好 {vals[-1]:>6.2f}x  "
                      f"正收益占比 {sum(1 for v in vals if v>1)/len(vals)*100:>5.1f}%")


if __name__ == "__main__":
    main()
