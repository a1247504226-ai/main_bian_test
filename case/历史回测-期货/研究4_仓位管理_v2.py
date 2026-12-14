# -*- coding: utf-8 -*-
"""
研究4 v2：用干净框架重测「鱼身理论」——上一版有单位混用bug，全部作废。

框架：
  · 固定敞口 1.0（不复利、无手数取整），只测规则本身的边际价值
  · 全程用复权价序列（信号与收益同口径），ATR 也用复权价
  · 止盈后设冷却期：必须等信号【重新触发】（从0变非0）才允许再开
  · 成本：每次敞口变化 |Δw| × 7bp

变体：
  base         基准：信号持仓，无止盈
  scale_in     分批建仓：信号触发开 0.5，盈利 k ATR 后加到 1.0
  trailing     移动止盈：从有利最高点回撤 m ATR 平仓（带冷却）
  time_exit    时间止盈：持仓超过 n 日平仓（带冷却）

所有方案在 FG+HC 等权组合上测，做 IS/OOS 拆分。
"""
import os
import json
import math
import statistics

import ft

HERE = ft.HERE
IS_END = "2018-12-31"
OOS_START = "2019-01-01"
COST = 0.0007


def series(syms):
    """返回按日期对齐的 (dates, {sym: {close, atr, sig}})"""
    data = {}
    for s in syms:
        b = ft.load(s)
        if not b:
            continue
        data[s] = {"bars": b, "atr": ft.atr(b), "sig": ft.sig_carry_trend(b)}
    dates = sorted(set.intersection(*[{x["date"] for x in d["bars"]} for d in data.values()]))
    idx = {s: {b["date"]: i for i, b in enumerate(d["bars"])} for s, d in data.items()}
    return dates, data, idx


def perf(rets):
    if not rets:
        return None
    eq = 1.0
    curve = []
    for r in rets:
        eq *= (1 + r)
        curve.append(eq)
    mdd, peak = 0.0, 1.0
    for v in curve:
        peak = max(peak, v)
        mdd = max(mdd, 1 - v / peak)
    n = len(rets)
    cagr = eq ** (ft.TRADING_DAYS / n) - 1
    sd = statistics.pstdev(rets) if n > 1 else 0.0
    return {"cagr": cagr, "mdd": mdd,
            "calmar": cagr / mdd if mdd > 1e-9 else 9.99,
            "sharpe": (statistics.mean(rets) / sd * math.sqrt(ft.TRADING_DAYS))
            if sd > 1e-12 else 0.0, "n": n}


def sub(dates, rets, lo=None, hi=None):
    return [r for d, r in zip(dates, rets)
            if (lo is None or d >= lo) and (hi is None or d <= hi)]


def run(syms, mode, param):
    dates, data, idx = series(syms)
    # 每腿状态
    stt = {s: {"w": 0.0, "dir": 0, "entry": None, "peak": None,
               "days": 0, "scaled": False, "cooldown": False} for s in data}
    rets, turns = [], []
    prev_w = {s: 0.0 for s in data}
    for t in range(1, len(dates)):
        dt = dates[t]
        day = 0.0
        for s, d in data.items():
            i = idx[s].get(dt)
            if i is None or i == 0:
                continue
            bars, A, sg = d["bars"], d["atr"], d["sig"]
            c0, c1 = bars[i - 1]["close"], bars[i]["close"]
            if c0 <= 0:
                continue
            r_ret = c1 / c0 - 1.0                       # 复权日收益
            q = stt[s]
            signal_now = sg[i - 1] if (i - 1) >= ft.WARMUP else 0

            # ── 持仓中的止盈/加仓判定 ──
            if q["w"] != 0 and q["entry"] is not None:
                q["days"] += 1
                fav = c1 * q["dir"]
                if q["peak"] is None or fav > q["peak"]:
                    q["peak"] = fav
                a = A[i - 1] if A[i - 1] > 0 else c0 * 0.01
                forced = False
                if mode == "trailing" and q["peak"] - fav >= param * a:
                    forced = True
                if mode == "time_exit" and q["days"] > param:
                    forced = True
                if mode == "scale_in" and not q["scaled"]:
                    if (c1 - q["entry"]) * q["dir"] >= param * a:
                        q["w"] = 1.0
                        q["scaled"] = True
                if forced:
                    day -= abs(q["w"]) * COST
                    turns.append(abs(q["w"]))
                    q.update({"w": 0.0, "dir": 0, "entry": None,
                              "peak": None, "days": 0, "scaled": False,
                              "cooldown": True})
                    prev_w[s] = 0.0
                    day += 0.0                          # 止盈当日不再持有
                    continue

            # ── 开仓/信号变化 ──
            if signal_now != q["dir"]:
                if signal_now == 0:
                    if q["w"] != 0:
                        day -= abs(q["w"]) * COST
                        turns.append(abs(q["w"]))
                    q.update({"w": 0.0, "dir": 0, "entry": None,
                              "peak": None, "days": 0, "scaled": False,
                              "cooldown": False})
                else:
                    if q["w"] != 0:                     # 反手：平旧
                        day -= abs(q["w"]) * COST
                        turns.append(abs(q["w"]))
                    w0 = 0.5 if mode in ("scale_in",) else 1.0
                    if mode in ("trailing", "time_exit") and q["cooldown"]:
                        w0 = 0.0                        # 冷却：必须等信号归零再触发
                    day -= abs(w0) * COST
                    turns.append(abs(w0))
                    q.update({"w": w0, "dir": signal_now, "entry": c1,
                              "peak": c1 * signal_now, "days": 0,
                              "scaled": (mode == "scale_in" and w0 == 1.0),
                              "cooldown": False})
                prev_w[s] = q["w"]

            # 冷却解除（信号归零时）
            if signal_now == 0 and q["cooldown"]:
                q["cooldown"] = False

            # ── 当日持仓收益 ──
            if q["w"] != 0:
                day += q["w"] * q["dir"] * r_ret
        rets.append(day / len(data))

    return {"dates": dates, "rets": rets, "turn": sum(turns),
            "full": perf(rets),
            "is": perf(sub(dates, rets, hi=IS_END)),
            "oos": perf(sub(dates, rets, lo=OOS_START)),
            "yearly": {y: perf([r for d, r in zip(dates, rets) if d[:4] == y])
                       for y in sorted({d[:4] for d in dates})}}


def main():
    syms = ["FG", "HC"]
    exp = [("base", None, "基准·信号满仓无止盈")]
    for k in (0.5, 1.0, 1.5, 2.0):
        exp.append(("scale_in", k, "分批建仓·盈利%.1fATR加满" % k))
    for m in (1.0, 1.5, 2.0, 3.0):
        exp.append(("trailing", m, "移动止盈·回撤%.1fATR" % m))
    for n in (20, 40, 60, 90):
        exp.append(("time_exit", n, "时间止盈·%d日" % n))

    print("=" * 108)
    print("鱼身理论迁移测试 · 固定敞口1.0 · FG+HC等权 · 复权价同口径")
    print("=" * 108)
    print("%-30s %8s %8s %8s %9s %9s %8s" %
          ("方案", "年化", "回撤", "Calmar", "IS", "OOS", "换手"))
    print("-" * 108)
    out = {"syms": syms, "results": []}
    for mode, param, label in exp:
        try:
            r = run(syms, mode, param)
        except Exception as e:
            print("%-30s 失败: %s" % (label, e))
            continue
        f_, i_, o_ = r["full"], r["is"], r["oos"]
        out["results"].append({"label": label, "mode": mode, "param": param,
                               "full": f_, "is": i_, "oos": o_, "turn": r["turn"],
                               "yearly": {y: v["cagr"] for y, v in r["yearly"].items()}})
        print("%-30s %7.2f%% %7.1f%% %8.2f %8.2f%% %8.2f%% %8.0f" %
              (label, f_["cagr"] * 100, f_["mdd"] * 100, f_["calmar"],
               i_["cagr"] * 100 if i_ else 0, o_["cagr"] * 100 if o_ else 0,
               r["turn"]))
    with open(os.path.join(HERE, "研究4.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\n已写出 研究4.json（覆盖有bug的旧版）")


if __name__ == "__main__":
    main()
