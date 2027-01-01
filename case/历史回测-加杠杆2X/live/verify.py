# -*- coding: utf-8 -*-
"""
交叉验证：实盘监测脚本 live_monitor.step() vs 回测引擎
1) 状态判定：随机抽 400 个历史时点，两者必须完全一致
2) 端到端：把历史数据注入 step()，重放全程，与引擎同参数对比
"""
import sys, os, datetime, random, bisect
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import live_monitor as L
import dataio as D
import engine as E

CST = datetime.timezone(datetime.timedelta(hours=8))
ST, FTL, DTL = D.load("1h"), D.load("4h"), D.load("1d")
# 参数一律从 config.json 读，改策略参数后验证自动跟随（不再写死 50/200）
_CFG = L.load_cfg()
_EF = int(_CFG.get("ema_fast", 50))
_ES = int(_CFG.get("ema_slow", L.CFG_DEFAULTS["ema_slow"]))
P = D.make("1h", "4h", entry_mode="state", ema_fast=_EF, ema_slow=_ES)
FT = E.build_filter(FTL, P)
ST_CLOSE = [b["t"] + P["st_ms"] for b in ST]
FI = E.align(FT, ST_CLOSE)
N = len(ST)


def engine_state(i):
    j = FI[i]
    if j < P["ema_slow"] + 1:
        return None
    up = (FT["ema_f"][j] > FT["ema_s"][j]) and (FT["close"][j] > FT["ema_s"][j])
    dn = (FT["ema_f"][j] < FT["ema_s"][j]) and (FT["close"][j] < FT["ema_s"][j])
    return 1 if up else (-1 if dn else 0)


def check_states():
    random.seed(5)
    idx = [N - 1] + random.sample(range(250, N - 1), 400)
    bad = miss = 0
    for i in sorted(idx):
        t_end = ST[i]["t"]
        ft = [b for b in FTL if b["t"] + 4 * 3600_000 <= ST_CLOSE[i]][-1000:]
        st = [b for b in ST if b["t"] <= t_end][-300:]
        if len(ft) < _ES + 1 or len(st) < 30:
            miss += 1
            continue
        c = [b["close"] for b in ft]
        ef, es = L.ema(c, _EF)[-1], L.ema(c, _ES)[-1]
        up = (ef > es) and (ft[-1]["close"] > es)
        dn = (ef < es) and (ft[-1]["close"] < es)
        lv = 1 if up else (-1 if dn else 0)
        es_ = engine_state(i)
        if es_ is None:
            miss += 1
            continue
        if lv != es_:
            bad += 1
            if bad <= 5:
                print(f"  [不一致] bar {i} "
                      f"{datetime.datetime.fromtimestamp(ST[i]['t']/1000, CST):%Y-%m-%d %H:%M} "
                      f"引擎 {es_} vs 实盘 {lv}")
    print(f"  状态判定：对比 {len(idx)-miss} 个时点，不一致 {bad} 个")


def replay():
    """把历史数据注入 step() 重放全程。"""
    st_t = [b["t"] for b in ST]
    ft_close = [b["t"] + 4 * 3600_000 for b in FTL]
    d1_close = [b["t"] + 86400_000 for b in DTL]
    st_cut = [bisect.bisect_right(st_t, ST[i]["t"]) for i in range(N)]
    ft_cut = [bisect.bisect_right(ft_close, ST[i]["t"] + 3600_000) for i in range(N)]
    d1_cut = [bisect.bisect_right(d1_close, ST[i]["t"] + 3600_000) for i in range(N)]
    cur = {"i": 0}

    def provider(symbol, interval, limit, closed_only=True):
        if interval == "1h":
            return ST[max(0, st_cut[cur["i"]] - limit):st_cut[cur["i"]]]
        if interval == "1d":
            return DTL[max(0, d1_cut[cur["i"]] - limit):d1_cut[cur["i"]]]
        return FTL[max(0, ft_cut[cur["i"]] - limit):ft_cut[cur["i"]]]

    def price_provider(symbol):
        return ST[cur["i"]]["close"]

    cfg = L.load_cfg()
    cfg = dict(cfg, email={"enabled": False}, initial_equity=1000)
    i0 = next(i for i, b in enumerate(ST) if b["t"] >=
              int(datetime.datetime(2017, 9, 20, tzinfo=CST).timestamp() * 1000))

    state = {"mode": "flat", "entry_price": 0.0, "entry_time": 0, "stop_price": 0.0,
             "cooldown_until": 0, "equity": 1000.0, "trades": 0, "last_email": 0}
    L.load_state = lambda: state
    saved = []
    L.save_state = lambda s: saved.append(dict(s))

    for i in range(i0, N):
        cur["i"] = i
        L.step(cfg, provider=provider, price_provider=price_provider)

    enters = sum(1 for e in saved if e.get("mode") in ("long", "short")
                 and e.get("entry_price"))
    print(f"  实盘脚本重放：终值 {state['equity']/1000:.2f}x，"
          f"累计开仓 {state['trades']} 次，最后状态 {state['mode']}")

    # 从 config.json 读参数，避免写死 cooldown 导致改配置后验证失配
    cd = int(cfg.get("cooldown_bars", 60))
    sl = float(cfg.get("stop_atr", L.CFG_DEFAULTS["stop_atr"]))
    lev = float(cfg.get("leverage", 2.0))
    smin = float(cfg.get("short_mayer_min", L.CFG_DEFAULTS["short_mayer_min"]) or 0.0)
    msp = float(cfg.get("max_stop_pct", 0.25))
    res = E.run(ST, FTL, D.make("1h", "4h", entry_mode="state", rr=0.0, sl_atr=sl,
                                state_exit=True, max_stop_pct=msp, cooldown=cd,
                                sizing="fixed", notional=lev, liquidate=True,
                                max_notional_mult=100.0,
                                ema_fast=_EF, ema_slow=_ES,
                                short_mayer_min=smin), start_i=i0, d1=DTL)
    print(f"  验证参数：cooldown={cd}根, sl_atr={sl}, max_stop_pct={msp:g}, 杠杆={lev:g}x, "
          f"EMA{_EF}/{_ES}, 空单Mayer下限={smin}（来自 config.json）")
    print(f"  回测引擎同参数：终值 {res['curve'][-1]/10000:.2f}x，{len(res['trades'])} 笔")
    print("  说明：实盘脚本按「轮询时刻」推进，引擎按「每根K线」推进；"
          "轮询间隔内的多次状态变化会被合并，因此笔数会略少。")


if __name__ == "__main__":
    print("=" * 78)
    print("交叉验证")
    print("=" * 78)
    check_states()
    print()
    replay()
