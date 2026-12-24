# -*- coding: utf-8 -*-
"""
第八轮研究：carry 腿核心参数优化 + 成本敏感性

carry 腿是策略的方向来源，但 CARRY_WIN(252) 和 CARRY_THR(0.4%) 从第一轮起就没扫过。
这里做：
  ① carry 窗口扫描：126 / 189 / 252 / 378 / 504
  ② carry 阈值扫描：0.2% / 0.4% / 0.8% / 1.5%
  ③ 成本敏感性：滑点 5bp → 10bp / 15bp（假设真实滑点比假设大，收益还站得住吗）
  ④ 单腿 vs 双腿：只做 FG / 只做 HC / FG+HC

全部用实盘口径（2万本金、auto手数、保证金预算、EMA15/45），统一 2014-03 起区间。
"""
import os
import json
import math
import statistics

import strategy_top2 as st

HERE = os.path.dirname(os.path.abspath(__file__))


def ema(v, n):
    out, a, prev = [], 2.0 / (n + 1), None
    for x in v:
        prev = x if prev is None else a * x + (1 - a) * prev
        out.append(prev)
    return out


def sig_with(bars, win, thr):
    """carry(win,thr) 与 EMA15/45 同向才持仓。"""
    c = [b["close"] for b in bars]
    ef, es = ema(c, st.MA_FAST), ema(c, st.MA_SLOW)
    n = len(bars)
    out = []
    for i in range(n):
        if i < win or i < st.MA_SLOW:
            out.append(0)
            continue
        s = sum(bars[j].get("gap", 0.0) for j in range(i - win + 1, i + 1))
        carry = 1 if s < -thr else (-1 if s > thr else 0)
        trend = 1 if ef[i] > es[i] else -1
        out.append(carry if carry == trend else 0)
    return out


def run(syms, win, thr, fee=None, slip=None):
    old_fee, old_slip = st.FEE, st.SLIP
    old_sig = st.signal
    old_inst = st.INSTRUMENTS
    if fee is not None:
        st.FEE = fee
    if slip is not None:
        st.SLIP = slip
    st.signal = lambda b: sig_with(b, win, thr)
    # 品种必须用 INSTRUMENTS 控制 —— backtest 内部走 active_instruments()，
    # 它只看 INSTRUMENTS / CAPITAL_TIERS，忽略函数参数 syms
    MULT = {"FG": (20, 0.09), "HC": (10, 0.07), "RB": (10, 0.07), "SA": (20, 0.09)}
    st.INSTRUMENTS = [(s, MULT[s][0], MULT[s][1]) for s in syms]
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        res = st.backtest(verbose=True)
    st.FEE, st.SLIP, st.signal, st.INSTRUMENTS = old_fee, old_slip, old_sig, old_inst
    if not res:
        return None
    txt = buf.getvalue()
    import re
    isv = re.search(r"样本内 ≤2018\s+年化\s+([\d.]+)%", txt)
    oos = re.search(r"样本外 ≥2019\s+年化\s+([\d.]+)%", txt)
    years = [(y, float(v)) for y, v in
             re.findall(r"(20\d\d)\s+[\d,]+\s+([+-][\d.]+)%", txt)]
    neg = [y for y, v in years if v < 0]
    worst = min(years, key=lambda x: x[1]) if years else ("-", 0.0)
    return {"cagr": res["cagr"], "mdd": res["mdd"],
            "calmar": res["cagr"] / res["mdd"] if res["mdd"] > 1e-9 else 9.99,
            "sharpe": res["sharpe"], "mult": res["mult"],
            "is": float(isv.group(1)) / 100 if isv else None,
            "oos": float(oos.group(1)) / 100 if oos else None,
            "n_neg": len(neg), "worst_year": worst[0], "worst": worst[1] / 100}


def main():
    out = {"window": [], "thresh": [], "cost": [], "legs": []}
    base = (st.CARRY_WIN, st.CARRY_THR)

    print("=" * 100)
    print("① carry 窗口扫描（阈值固定 %.2f%%，FG+HC）" % (st.CARRY_THR * 100))
    print("=" * 100)
    print("%-10s %8s %8s %8s %9s %9s %8s" %
          ("窗口", "年化", "回撤", "Calmar", "IS", "OOS", "负年"))
    for w in (126, 189, 252, 378, 504):
        r = run(["FG", "HC"], w, st.CARRY_THR)
        if r:
            out["window"].append({"win": w, **r})
            print("%-10s %7.2f%% %7.1f%% %8.2f %8.2f%% %8.2f%% %7d"
                  % ("%d日" % w, r["cagr"] * 100, r["mdd"] * 100, r["calmar"],
                     r["is"] * 100 if r["is"] else 0,
                     r["oos"] * 100 if r["oos"] else 0, r["n_neg"]))

    print()
    print("=" * 100)
    print("② carry 阈值扫描（窗口固定 %d日，FG+HC）" % st.CARRY_WIN)
    print("=" * 100)
    print("%-10s %8s %8s %8s %9s %9s %8s" %
          ("阈值", "年化", "回撤", "Calmar", "IS", "OOS", "负年"))
    for t in (0.002, 0.004, 0.008, 0.015):
        r = run(["FG", "HC"], st.CARRY_WIN, t)
        if r:
            out["thresh"].append({"thr": t, **r})
            print("%-10s %7.2f%% %7.1f%% %8.2f %8.2f%% %8.2f%% %7d"
                  % ("%.1f%%" % (t * 100), r["cagr"] * 100, r["mdd"] * 100,
                     r["calmar"], r["is"] * 100 if r["is"] else 0,
                     r["oos"] * 100 if r["oos"] else 0, r["n_neg"]))

    print()
    print("=" * 100)
    print("③ 成本敏感性（真实滑点可能比 5bp 大）")
    print("=" * 100)
    print("%-16s %8s %8s %8s %9s %9s" %
          ("成本", "年化", "回撤", "Calmar", "IS", "OOS"))
    for slip in (0.0005, 0.0010, 0.0015, 0.0020):
        r = run(["FG", "HC"], base[0], base[1], slip=slip)
        if r:
            out["cost"].append({"slip": slip, **r})
            print("%-16s %7.2f%% %7.1f%% %8.2f %8.2f%% %8.2f%%"
                  % ("手续费2bp+滑点%.0fbp" % (slip * 10000), r["cagr"] * 100,
                     r["mdd"] * 100, r["calmar"],
                     r["is"] * 100 if r["is"] else 0, r["oos"] * 100 if r["oos"] else 0))

    print()
    print("=" * 100)
    print("④ 单腿 vs 双腿（2万本金）")
    print("=" * 100)
    print("%-10s %8s %8s %8s %9s %9s %8s" %
          ("组合", "年化", "回撤", "Calmar", "IS", "OOS", "负年"))
    for name, syms in (("仅FG", ["FG"]), ("仅HC", ["HC"]), ("FG+HC", ["FG", "HC"])):
        r = run(syms, base[0], base[1])
        if r:
            out["legs"].append({"legs": name, **r})
            print("%-10s %7.2f%% %7.1f%% %8.2f %8.2f%% %8.2f%% %7d"
                  % (name, r["cagr"] * 100, r["mdd"] * 100, r["calmar"],
                     r["is"] * 100 if r["is"] else 0,
                     r["oos"] * 100 if r["oos"] else 0, r["n_neg"]))

    with open(os.path.join(HERE, "研究6.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\n已写出 研究6.json")


if __name__ == "__main__":
    main()
