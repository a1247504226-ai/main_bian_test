# -*- coding: utf-8 -*-
"""
第五轮研究：本金加到多少最划算？10 万内行不行？

两个维度：
  A 收益：不同本金下的年化 / 回撤 / Calmar
  B 稳定：逐年收益标准差、负年数、最差年份、样本外衰减

两种情况分开测：
  ① 自动分层：按 CAPITAL_TIERS 加品种（2万 FG+HC → 3万+RB+SA → 6万+PF+CF ...）
  ② 固定两腿：始终 FG+HC，只加本金（隔离"加品种"的影响）

注意：backtest 是复利模拟（从 EQUITY 起涨），手数随权益动态放大。
"""
import os
import io
import re
import json
import contextlib
import statistics

import strategy_top2 as st

HERE = ft.HERE if False else os.path.dirname(os.path.abspath(__file__))
EQUITY_LEVELS = [20000, 30000, 50000, 60000, 80000, 100000, 110000,
                 150000, 160000, 200000]


def run_one(eq, fixed_two=False):
    st.EQUITY = float(eq)
    old = st.INSTRUMENTS
    if fixed_two:
        st.INSTRUMENTS = [("FG", 20, 0.09), ("HC", 10, 0.07)]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        res = st.backtest(verbose=True)
    st.INSTRUMENTS = old
    txt = buf.getvalue()
    if not res:
        return None
    # 解析样本内外
    isv = re.search(r"样本内 ≤2018\s+年化\s+([\d.]+)%\s+区间回撤\s+([\d.]+)%", txt)
    oos = re.search(r"样本外 ≥2019\s+年化\s+([\d.]+)%\s+区间回撤\s+([\d.]+)%", txt)
    years = [(y, float(v)) for y, v in re.findall(r"(20\d\d)\s+[\d,]+\s+([+-][\d.]+)%", txt)]
    neg = [y for y, v in years if v < 0]
    worst = min(years, key=lambda x: x[1]) if years else ("-", 0.0)
    syms = sorted(set(re.findall(r"([A-Z]{1,2})\d+\s+(\d+) 次", txt)))
    # 品种数
    active = st.active_instruments(float(eq))
    return {"equity": eq,
            "cagr": res["cagr"], "mdd": res["mdd"],
            "calmar": res["cagr"] / res["mdd"] if res["mdd"] > 1e-9 else 9.99,
            "sharpe": res["sharpe"], "mult": res["mult"],
            "is": float(isv.group(1)) / 100 if isv else None,
            "oos": float(oos.group(1)) / 100 if oos else None,
            "n_syms": len(active), "syms": [x[0] for x in active],
            "yearly": {y: v / 100 for y, v in years},
            "yearly_sd": statistics.pstdev([v for _, v in years]) / 100 if years else None,
            "n_neg": len(neg), "neg_years": neg,
            "worst_year": worst[0], "worst": worst[1] / 100}


def main():
    out = {"levels": EQUITY_LEVELS, "auto": [], "fixed": []}
    print("=" * 118)
    print("① 自动分层（本金涨了自动加品种）")
    print("=" * 118)
    print("%8s %5s %9s %8s %8s %8s %8s %8s %8s %8s"
          % ("本金", "品种", "年化", "回撤", "Calmar", "Sharpe", "IS", "OOS", "负年", "最差年"))
    print("-" * 118)
    for eq in EQUITY_LEVELS:
        r = run_one(eq, fixed_two=False)
        if r:
            out["auto"].append(r)
            print("%8s %5d %8.2f%% %7.1f%% %8.2f %8.2f %7s %7s %7d %6s %+5.1f%%"
                  % (format(eq, ","), r["n_syms"], r["cagr"] * 100, r["mdd"] * 100,
                     r["calmar"], r["sharpe"],
                     ("%.1f%%" % (r["is"] * 100)) if r["is"] else "—",
                     ("%.1f%%" % (r["oos"] * 100)) if r["oos"] else "—",
                     r["n_neg"], r["worst_year"], r["worst"] * 100))

    print()
    print("=" * 118)
    print("② 固定 FG+HC 两腿（只加本金，不加品种）—— 隔离品种影响")
    print("=" * 118)
    print("%8s %9s %8s %8s %8s %8s %8s %8s"
          % ("本金", "年化", "回撤", "Calmar", "Sharpe", "IS", "OOS", "最差年"))
    print("-" * 118)
    for eq in EQUITY_LEVELS:
        r = run_one(eq, fixed_two=True)
        if r:
            out["fixed"].append(r)
            print("%8s %8.2f%% %7.1f%% %8.2f %8.2f %7s %7s %6s %+5.1f%%"
                  % (format(eq, ","), r["cagr"] * 100, r["mdd"] * 100,
                     r["calmar"], r["sharpe"],
                     ("%.1f%%" % (r["is"] * 100)) if r["is"] else "—",
                     ("%.1f%%" % (r["oos"] * 100)) if r["oos"] else "—",
                     r["worst_year"], r["worst"] * 100))

    with open(os.path.join(HERE, "研究5.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\n已写出 研究5.json")


if __name__ == "__main__":
    main()
