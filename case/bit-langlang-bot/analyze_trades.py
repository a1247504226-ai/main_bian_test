"""用公开的 60 笔真实交割单反推 bit浪浪 的开仓形态特征。

数据来源：bitfupanju.top/api/trades.js（免费版前 60 笔，含开平仓时间/价格/杠杆/保证金/持仓分钟）
对齐行情：data/alts_1h/*.npz（1h K线 + 成交额）
"""
from __future__ import annotations

import json
import re

import numpy as np
import pandas as pd
import requests

from backtest_breakout import ema, load_assets

URL = "https://www.bitfupanju.top/api/trades.js?v=20261111d"


def load_trades(url: str = URL) -> pd.DataFrame:
    t = requests.get(url, timeout=20).text
    m = re.search(r"window\.TRADES=(\[.*?\]);?\s*$", t, re.S)
    return pd.DataFrame(json.loads(m.group(1)))


def features(df: pd.DataFrame, assets: dict) -> pd.DataFrame:
    rows = []
    for _, r in df.iterrows():
        sym = r["pair"].replace("-USDT-SWAP", "USDT")
        a = assets.get(sym)
        if a is None:
            continue
        ts = int(pd.to_datetime(r["in"], utc=True).timestamp() * 1000)
        j = int(np.searchsorted(a.ts, ts, side="right")) - 1
        if j < 65:
            continue
        c = a.c[j]
        c1, c3, c24 = a.c[max(0, j - 1)], a.c[max(0, j - 3)], a.c[max(0, j - 24)]
        hi20 = float(np.max(a.h[j - 20:j]))
        lo20 = float(np.min(a.l[j - 20:j]))
        qv20 = float(np.mean(a.qv[j - 20:j]))
        atr14 = float(a.atr14[j])
        side = 1 if r["side"] == "多" else -1
        rows.append({
            "id": r["id"], "pair": sym, "side": r["side"], "lev": r["lev"],
            "mins": r["mins"], "pnl": r["pnl"], "ret": r["ret"],
            "pos_in_box": (c - lo20) / max(hi20 - lo20, 1e-9),       # 0=箱体底 1=箱体顶
            "ret_1h": (c / c1 - 1) * side,                            # 顺开仓方向 1h 涨幅
            "ret_3h": (c / c3 - 1) * side,
            "ret_24h": (c / c24 - 1) * side,
            "dist_hi20": (c / hi20 - 1) * side,                       # 距 20 根高点
            "qvol_mult": a.qv[j] / max(qv20, 1e-9),
            "ema20_60": (a.e20[j] / a.e60[j] - 1) * side,             # 顺方向均线排列
            "atr_pct": atr14 / c,
            "box_range": (hi20 - lo20) / lo20,
        })
    return pd.DataFrame(rows)


def main():
    df = load_trades()
    assets = load_assets()
    f = features(df, assets)
    print(f"对齐成功 {len(f)} / {len(df)} 笔\n")
    print("=== 开仓形态特征（按开仓方向取符号，正数=顺势）===")
    cols = ["pos_in_box", "ret_1h", "ret_3h", "ret_24h", "dist_hi20",
            "qvol_mult", "ema20_60", "atr_pct", "box_range"]
    print(f[cols].describe(percentiles=[.1, .25, .5, .75, .9]).T[["10%", "25%", "50%", "75%", "90%", "mean"]].round(3).to_string())

    print("\n=== 按多/空拆分中位数 ===")
    print(f.groupby("side")[cols].median().round(3).to_string())

    print("\n=== 按盈亏拆分中位数 ===")
    f["win"] = f.pnl > 0
    print(f.groupby("win")[cols].median().round(3).to_string())

    print("\n=== 持仓时长分布（分钟）===")
    print(df["mins"].describe(percentiles=[.25, .5, .75, .9]).round(1).to_dict())
    print("≤30分钟占比:", round((df["mins"] <= 30).mean(), 3),
          "其盈亏:", round(df.loc[df["mins"] <= 30, "pnl"].sum(), 1))
    print(">30分钟占比:", round((df["mins"] > 30).mean(), 3),
          "其盈亏:", round(df.loc[df["mins"] > 30, "pnl"].sum(), 1))
    print("\n=== 关键分布 ===")
    print("杠杆:", df.lev.value_counts().to_dict())
    print("标的:", df.pair.value_counts().to_dict())
    print("方向:", df.side.value_counts().to_dict())
    win = df[df.pnl > 0]
    loss = df[df.pnl <= 0]
    print(f"胜率 {len(win)/len(df):.1%}  均盈 {win.pnl.mean():.1f}U  均亏 {loss.pnl.mean():.1f}U  "
          f"盈亏比 {win.pnl.mean()/abs(loss.pnl.mean()):.2f}  净收益 {df.pnl.sum():.1f}U")


if __name__ == "__main__":
    main()
