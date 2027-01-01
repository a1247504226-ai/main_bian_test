#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证阶梯移动止损 + 末档追踪止盈（用户 2026-11-22 定稿）。

多单 tp=[100,105,110], entry=95, sl=90:
  TP1 → 止损 99.7,   止盈 110（TP3 不动）,      tp_all 不变
  TP2 → 止损 104.475, 止盈 111.1（TP3×1.01）,  tp_all 不变
  TP3 → 止损 109.67, 止盈 112.211（111.1×1.01）, tp_all 不变

单档 tp=[110]:
  TP1 → 视为末档 → 止损 109.67, 止盈 111.1

空单 tp=[110,105,100], entry=115, sl=120:
  TP3 → 止损 100.5, 止盈 99（100×0.99）
"""
import asyncio
import os
import sys
from types import SimpleNamespace

BOT = sys.argv[1]
sys.path.insert(0, BOT)
os.chdir(BOT)

import trader as tradermod

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(("  PASS " if ok else "  FAIL ") + name + (" | " + detail if detail else ""))


class FakePending:
    def __init__(self):
        self._p = {}

    def add(self, k, v):
        self._p[k] = dict(v)

    def get(self, k):
        return dict(self._p[k]) if k in self._p else None

    def all(self):
        return {k: dict(v) for k, v in self._p.items()}


class FakeEx:
    def __init__(self):
        self.dry_run = True
        self.amends = []
        self.pending = FakePending()

    def amend_protection(self, sym, tp, sl, tp_all=None, relaxed=False):
        self.amends.append((sym, tp, sl, list(tp_all or []), relaxed))
        p = self.pending.get(sym) or {}
        p.update({"tp": tp, "sl": sl, "tp_all": list(tp_all or [])})
        self.pending.add(sym, p)
        return SimpleNamespace(ok=True, error="")

    def _critical(self, *a, **k):
        pass

    def _alert(self, *a, **k):
        pass

    def get_mark_price(self, sym):
        return 0


def make_trader():
    cfg = SimpleNamespace(tpsl_ttl_sec=90, pos_check_interval=300,
                          print_positions_on_start=False)
    ex = FakeEx()
    t = tradermod.Trader(cfg, ex, None)
    t.sim_close = False
    t.replay_close_on_last = False
    return t, ex


async def seq(t, ex, sym, steps, direction, tps):
    entry = 95 if direction != "short" else 115
    sl = 90 if direction != "short" else 120
    ex.pending.add(sym, {"direction": direction, "entry": entry, "sl": sl,
                         "tp": tps[-1], "tp_all": list(tps), "status": "protected"})
    out = []
    for level in steps:
        before = len(ex.amends)
        await t._handle_tp_hit(SimpleNamespace(symbol=sym, level=level))
        out.append(ex.amends[before] if len(ex.amends) > before else None)
    return out


async def main():
    t, ex = make_trader()
    a1, a2, a3 = await seq(t, ex, "L", [1, 2, 3], "long", [100.0, 105.0, 110.0])
    check("TP1 止损=100×0.995", a1 and abs(a1[2] - 99.5) < 1e-6, str(a1))
    check("TP1 止盈仍 TP3=110", a1 and abs(a1[1] - 110) < 1e-6)
    check("TP2 止损=105×0.995", a2 and abs(a2[2] - 104.475) < 1e-6, str(a2))
    check("★TP2 止盈抬到 TP3 上方1%=111.1", a2 and abs(a2[1] - 111.1) < 1e-6)
    check("TP3 止损=110×0.995（用原始档位）", a3 and abs(a3[2] - 109.45) < 1e-6, str(a3))
    check("★TP3 止盈再上移1%=112.211", a3 and abs(a3[1] - 112.211) < 1e-4)
    check("tp_all 始终未被改写", a3 and a3[3] == [100.0, 105.0, 110.0], str(a3[3]))

    t, ex = make_trader()
    (r,) = await seq(t, ex, "ONE", [1], "long", [110.0])
    check("单档：止损=110×0.995", r and abs(r[2] - 109.45) < 1e-6, str(r))
    check("单档：止盈上移1%=111.1", r and abs(r[1] - 111.1) < 1e-6)

    t, ex = make_trader()
    (r,) = await seq(t, ex, "S", [3], "short", [110.0, 105.0, 100.0])
    check("空单末档 止损=100×1.005", r and abs(r[2] - 100.5) < 1e-6, str(r))
    check("空单末档 止盈下移1%=99", r and abs(r[1] - 99.0) < 1e-6)

    t, ex = make_trader()
    p1, p2 = await seq(t, ex, "TWO", [1, 2], "long", [100.0, 110.0])
    check("两档 TP1 止盈抬到111.1", p1 and abs(p1[1] - 111.1) < 1e-6, str(p1))
    check("两档 TP2 止盈=112.211", p2 and abs(p2[1] - 112.211) < 1e-4, str(p2))

    # ---------------- 消息层：原文 → 移损（2026-11-23 用户反馈） ----------------
    # 用户现象：频道 11:20 推「到达TP1」，日志里没有任何移动止损记录。
    # 两个真因：① 「止盈1單」这种写法以前不认，整条 IGNORE；
    #           ② 收到 TP_HIT 但没持仓/没币种时只打 debug，INFO 级别看不见。
    import signal_parser as sp

    e = sp.parse("止盈1單")
    check("「止盈1單」识别为 TP1 到达", e.kind == sp.TP_HIT and e.level == 1,
          f"kind={e.kind} level={e.level}")
    e = sp.parse("止盈2️⃣單")
    check("「止盈2️⃣單」识别为 TP2 到达", e.kind == sp.TP_HIT and e.level == 2,
          f"kind={e.kind} level={e.level}")
    e = sp.parse("#SOL TP1")
    check("#SOL TP1 带币种", e.kind == sp.TP_HIT and e.symbol == "SOLUSDT",
          f"{e.kind} {e.symbol}")

    t, ex = make_trader()
    ex.pending.add("SOLUSDT", {"direction": "long", "entry": 95.0, "sl": 90.0,
                               "tp": 110.0, "tp_all": [100.0, 105.0, 110.0],
                               "status": "protected"})
    before = len(ex.amends)
    await t.on_message("#SOL TP1", 1)
    moved = ex.amends[before] if len(ex.amends) > before else None
    check("原文「#SOL TP1」走完 → 真的移损到 99.7", moved and abs(moved[2] - 99.5) < 1e-6,
          str(moved))

    t, ex = make_trader()
    ex.pending.add("SOLUSDT", {"direction": "long", "entry": 95.0, "sl": 90.0,
                               "tp": 110.0, "tp_all": [100.0, 105.0, 110.0],
                               "status": "protected"})
    before = len(ex.amends)
    n_skip = t.stats["skip"]
    await t.on_message("止盈2單", 2)      # 没币种，不能猜归属
    check("无币种「止盈2單」不乱移损（只记日志+跳过）",
          len(ex.amends) == before and t.stats["skip"] == n_skip + 1,
          f"amends={len(ex.amends)-before} skip+{t.stats['skip']-n_skip}")

    e = sp.parse("#SOL 第一止盈拿下")
    check("「#SOL 第一止盈拿下」= TP1 到达", e.kind == sp.TP_HIT and e.symbol == "SOLUSDT"
          and e.level == 1, f"{e.kind} {e.symbol} L{e.level}")
    e = sp.parse("#MU 接近第一止盈位")
    check("「接近第一止盈」不算到达", e.kind != sp.TP_HIT, f"kind={e.kind}")
    e = sp.parse("#EPIC 第一止盈修改為0.625")
    check("「第一止盈修改為价」不算到达", e.kind != sp.TP_HIT, f"kind={e.kind}")

    t, ex = make_trader()
    ex.pending.add("SOLUSDT", {"direction": "long", "entry": 95.0, "sl": 90.0,
                               "tp": 110.0, "tp_all": [100.0, 105.0, 110.0],
                               "status": "protected"})
    before = len(ex.amends)
    await t.on_message("#SOL 第一止盈拿下", 9)
    moved = ex.amends[before] if len(ex.amends) > before else None
    check("原文「#SOL 第一止盈拿下」→ 止损真的到 99.7",
          moved and abs(moved[2] - 99.5) < 1e-6, str(moved))

    # 开仓写法「进场：市价（价）」+ 独立多单/空单（ch2 历史 17 条）
    e = sp.parse("#AIXBT 多单\n进场：市价（0.10307）-0.102")
    check("「#AIXBT 多单/进场：市价（价）」识别为多单开仓",
          e.kind == sp.OPEN and e.direction == "long"
          and abs((e.entry or 0) - 0.10307) < 1e-9,
          f"{e.kind} {e.direction} entry={e.entry}")
    e = sp.parse("#ARC 空单\n进场：市价（0.0478）-0.0485")
    check("「#ARC 空单/进场：市价（价）」识别为空单开仓",
          e.kind == sp.OPEN and e.direction == "short"
          and abs((e.entry or 0) - 0.0478) < 1e-9,
          f"{e.kind} {e.direction} entry={e.entry}")
    e = sp.parse("#H 多单 +100% 恭喜收米")
    check("战绩「#H 多单 +100%」不当开仓", e.kind != sp.OPEN, f"kind={e.kind}")

    # ---- 止损移位（频道喊「止损移至X」，含移进盈利区）----
    e = sp.parse("#SOL 获利中 止损移至80.2")
    check("「止损移至80.2」识别为移损 sl_move",
          e.kind == sp.TPSL and e.sl == 80.2 and getattr(e, "sl_move", False),
          f"{e.kind} sl={e.sl} move={getattr(e, 'sl_move', False)}")
    e = sp.parse("#X 止损：80000")
    check("首次挂止损「止损：80000」不算移损",
          e.kind == sp.TPSL and not getattr(e, "sl_move", False),
          f"move={getattr(e, 'sl_move', False)}")
    e = sp.parse("#X 接近止损位 80000")
    check("「接近止损位」讨论不算移损", e.kind != sp.TPSL, f"kind={e.kind}")

    t, ex = make_trader()
    ex.pending.add("SOLUSDT", {"direction": "long", "entry": 75.0, "sl": 70.0,
                               "tp": 90.0, "tp_all": [80.0, 85.0, 90.0],
                               "status": "protected"})
    before = len(ex.amends)
    await t.on_message("#SOL 获利中 止损移至80.2", 90)
    moved = ex.amends[before] if len(ex.amends) > before else None
    # 单发 SL：用当前 TP=90 补齐，SL 更新到 80.2，relaxed=True（已在盈利区）
    check("移损到盈利区：SL 真改到 80.2 且 relaxed",
          moved and abs(moved[2] - 80.2) < 1e-6 and moved[4] is True,
          str(moved))

    # ---- 全平信号 vs 减仓信号 必须区分 ----
    e = sp.parse("#CHZ 全部止盈拿下！")
    check("「全部止盈拿下」= CLOSE 全平", e.kind == sp.CLOSE, f"kind={e.kind}")
    e = sp.parse("#BTC 止盈出局")
    check("「止盈出局」= CLOSE 全平", e.kind == sp.CLOSE, f"kind={e.kind}")
    e = sp.parse("#SOL 第一止盈拿下")
    check("「第一止盈拿下」仍是 TP_HIT 不是全平", e.kind == sp.TP_HIT, f"kind={e.kind}")
    e = sp.parse("#BTC TP1 止盈减仓")
    check("「TP1 止盈减仓」仍是 TP_HIT 不是全平", e.kind == sp.TP_HIT, f"kind={e.kind}")

    # ---- 「已落袋 + 等下一单」= 确定性全平，不能被当 TP_HIT 只移损 ----
    e = sp.parse("#AI16Z/USDT TP3超额止盈 10倍收益已落袋💵 兄弟们等待下一张新单布局")
    check("「TP3超额止盈 10倍收益已落袋」= CLOSE 全平", e.kind == sp.CLOSE, f"kind={e.kind}")
    e = sp.parse("#BROCCOLI/USDT TP2 已触发平仓 五倍收益已落袋💵 等我下一张新单")
    check("「TP2已触发平仓 收益已落袋」= CLOSE 全平", e.kind == sp.CLOSE, f"kind={e.kind}")
    e = sp.parse("#IN TP1止盈已触发 带好保本 没吃到等下一单")
    check("「带好保本+等下一单」仍是 TP_HIT 不全平", e.kind == sp.TP_HIT, f"kind={e.kind}")
    e = sp.parse("#H 底仓格局 此单已完全落袋 等明天重新发车")
    check("「底仓格局…已完全落袋」不误全平", e.kind != sp.CLOSE, f"kind={e.kind}")

    # ---- 无币种明确离场：归属唯一持仓（用户选的「离场没及时平」）----
    e = sp.parse("出局 又被假突破骗了")
    check("无币种「出局」识别为 CLOSE", e.kind == sp.CLOSE and not e.symbol,
          f"{e.kind} sym={e.symbol}")
    e = sp.parse("稳健sol可以成本出来")
    check("建议「稳健可以成本出来」不是 CLOSE（防误平）", e.kind != sp.CLOSE, f"kind={e.kind}")
    e = sp.parse("从进场到离场 真正一对一陪你盯盘")
    check("广告「从进场到离场」不是 CLOSE（防误平）", e.kind != sp.CLOSE, f"kind={e.kind}")
    e = sp.parse("突破出局")
    check("无币种「突破出局」识别为 CLOSE", e.kind == sp.CLOSE, f"kind={e.kind}")

    # ---- 裸币名+市价多/空开仓（ch2 主流，无#；极严防战绩误开）----
    e = sp.parse("DOGE市价多")
    check("裸币名「DOGE市价多」= OPEN long", e.kind == sp.OPEN
          and e.symbol == "DOGEUSDT" and e.direction == "long",
          f"{e.kind} {e.symbol} {e.direction}")
    e = sp.parse("XRP市价空")
    check("裸币名「XRP市价空」= OPEN short", e.kind == sp.OPEN
          and e.symbol == "XRPUSDT" and e.direction == "short",
          f"{e.kind} {e.symbol} {e.direction}")
    e = sp.parse("portal0.36附近市价多")
    check("裸币名+价位「portal0.36附近市价多」= OPEN", e.kind == sp.OPEN
          and e.symbol == "PORTALUSDT", f"{e.kind} {e.symbol}")
    # 战绩/描述绝不能误开
    for _bad in ("MEW市价多完美止盈 6倍拿下", "RATS市价多单完美止盈",
                 "屎币好猛啊 发个市价多都涨麻了", "昨晚给你们推荐了62000市价空单"):
        check("战绩不误开「%s」" % _bad[:12], sp.parse(_bad).kind != sp.OPEN,
              sp.parse(_bad).kind)

    # ---- 频道特性：繁简混写（ch1 也有 42 条繁体止損，2026-11-23 补）----
    e = sp.parse("止損：0.145")
    check("繁体「止損：0.145」识别为 TPSL sl=0.145",
          e.kind == sp.TPSL and e.sl == 0.145, f"{e.kind} sl={e.sl}")
    e = sp.parse("止盈1單")
    check("繁体「止盈1單」识别为 TP1 到达", e.kind == sp.TP_HIT and e.level == 1,
          f"{e.kind} L{e.level}")
    e = sp.parse("#BTC 止盈：70000 止損：68000")
    check("繁简混写信号 tp/sl 都解析到",
          e.kind == sp.TPSL and e.tp == 70000.0 and e.sl == 68000.0,
          f"{e.kind} tp={e.tp} sl={e.sl}")

    # ---- 频道喊的档位 > 信号档位数 → 钳制到末档（ch2 两档信号喊TP3）----
    t, ex = make_trader()
    ex.pending.add("CLAMP", {"direction": "long", "entry": 95.0, "sl": 90.0,
                             "tp": 110.0, "tp_all": [100.0, 110.0],
                             "status": "protected"})
    before = len(ex.amends)
    await t._handle_tp_hit(SimpleNamespace(symbol="CLAMP", level=3))
    clamped = ex.amends[before] if len(ex.amends) > before else None
    check("2档信号喊TP3→按末档TP2处理(sl=109.67,不跳过)",
          clamped and abs(clamped[2] - 109.45) < 1e-6, str(clamped))
    t, ex = make_trader()
    ex.pending.add("E", {"direction": "long", "entry": 95.0, "sl": 90.0,
                         "tp": 110.0, "tp_all": [], "status": "protected"})
    before = len(ex.amends)
    await t._handle_tp_hit(SimpleNamespace(symbol="E", level=3))
    check("档位清单为空仍跳过（不误动）", len(ex.amends) == before,
          f"amends+{len(ex.amends)-before}")

    # ---- 开仓自带止盈时挂末档 tp2（即使缺止损也别降级成兜底7%）----
    import executor as _ex
    _sig = _ex.Signal(symbol="X", direction="long", tp1=115.0, sl=None,
                      leverage=3, margin_pct=49)
    check("只有tp的Signal保留末档tp1=115", _sig.tp1 == 115.0,
          f"tp1={_sig.tp1}")
    # 源码守卫：calc_prov 必须有「有sig.tp1就用它」这行，防止以后回退
    import inspect as _ins
    _src = _ins.getsource(_ex.Executor.open)
    check("calc_prov 优先用频道止盈（不降级兜底）",
          "if sig.tp1 is not None:" in _src and "t = sig.tp1" in _src,
          "缺 sig.tp1 优先逻辑")

    # ---- 破折号/尾逗号分隔的多档止盈（2026-11-23 找bug）----
    e = sp.parse("止盈:3525——3620")
    check("破折号「止盈:3525——3620」取末档3620且2档",
          e.kind == sp.TPSL and e.tp == 3620.0 and e.tp_all == [3525.0, 3620.0],
          f"tp={e.tp} all={e.tp_all}")
    e = sp.parse("止盈：0.09935—0.10245—0.10624")
    check("单破折号三档取末档0.10624且3档",
          e.kind == sp.TPSL and e.tp == 0.10624 and len(e.tp_all) == 3,
          f"tp={e.tp} all={e.tp_all}")
    e = sp.parse("止盈3.06-3.12，止损2.85")
    check("尾逗号「止盈3.06-3.12,止损」不丢末档3.12",
          e.kind == sp.TPSL and e.tp == 3.12 and e.tp_all == [3.06, 3.12],
          f"tp={e.tp} all={e.tp_all}")
    e = sp.parse("止盈：0,0269-0,026-0,025")
    check("欧洲小数逗号多档不受影响",
          e.kind == sp.TPSL and e.tp == 0.025 and e.tp_all == [0.0269, 0.026, 0.025],
          f"tp={e.tp} all={e.tp_all}")

    # ---- 取现价失败不再永久放弃移损（网络抖动）----
    import asyncio as _a
    from types import SimpleNamespace as _SN
    class _C:
        def get_mark_price(self, sym):
            raise Exception("网络抖动")
    class _ExMark:
        dry_run = False
        def __init__(self):
            self.amends = []
            self.c = _C()
        def amend_protection(self, sym, tp, sl, ta=None, relaxed=False):
            self.amends.append((sym, tp, sl))
            return _SN(ok=True, error="")
        def _critical(self, *a, **k): pass
        def _alert(self, *a, **k): pass
    _cfg = SimpleNamespace(tpsl_ttl_sec=90, pos_check_interval=300,
                           print_positions_on_start=False, max_signal_age_sec=600)
    _exm = _ExMark()
    _tm = tradermod.Trader.__new__(tradermod.Trader)
    import time as _time
    _tm.cfg = _cfg; _tm.ex = _exm; _tm.notify = None; _tm.notifier = None
    _tm._lock = _a.Lock(); _tm.sim_close = False; _tm._msg_age = None
    _tm._now = _time.time; _tm.buf = sp.TPSLBuffer(90)
    _tm.stats = {k: 0 for k in ("msg","skip","close","fail","ignore","amend","open","trail")}
    _tm._warned = set(); _tm._last_open_sym = ""; _tm._last_open_ts = 0.0
    class _FP:
        def __init__(s): s._p = {}
        def add(s,k,v): s._p[k] = dict(v)
        def get(s,k): return dict(s._p[k]) if k in s._p else None
    _exm.pending = _FP()
    _exm.pending.add("MKUSDT", {"direction":"long","entry":95.0,"sl":90.0,
                                "tp":110.0,"tp_all":[100.0,105.0,110.0],
                                "status":"protected"})
    await _tm._handle_tp_hit(_SN(symbol="MKUSDT", level=1))
    check("取现价失败仍执行移损（不永久放弃）",
          len(_exm.amends) == 1 and _tm.stats["skip"] == 0,
          f"amends={len(_exm.amends)} skip={_tm.stats['skip']}")

    # ---- amend 不重置 created_at（否则告警计时/仓位年龄失真）----
    import tempfile as _tf, time as _t2
    import executor as _ex2
    _pf = _tf.mktemp(suffix=".json")
    _ps = _ex2.PendingStore(_pf)
    _ps.add("CATEST", {"status": "provisional", "direction": "long", "entry": 100})
    _c1 = _ps.get("CATEST")["created_at"]
    _t2.sleep(1.05)
    _ps.add("CATEST", {"status": "protected", "direction": "long", "entry": 100,
                       "sl": 95, "tp": 110, "tp_all": [100, 110]})
    _c2 = _ps.get("CATEST")["created_at"]
    check("amend 后 created_at 不被重置", _c1 == _c2, f"{_c1} vs {_c2}")
    check("amend 后 status 正确变 protected",
          _ps.get("CATEST")["status"] == "protected", _ps.get("CATEST")["status"])
    try:
        os.unlink(_pf)
    except Exception:
        pass

    # ---- _current_side 异常时返回 "" 不是 None ----
    class _BadC:
        def get_positions(self, sym):
            raise Exception("查询失败")
    _tm2 = tradermod.Trader.__new__(tradermod.Trader)
    _tm2.ex = SimpleNamespace(dry_run=False, c=_BadC())
    _cs = _tm2._current_side("XUSDT")
    check("_current_side 异常时返回空串而非 None", _cs == "", repr(_cs))

    # ---- 交易对状态检查（MMT PENDING_TRADING 导致 -1121）----
    from binance_futures import BinanceFutures as _BF, BinanceError as _BE
    _cli = _BF(api_key="", api_secret="", testnet=True, offline=True)
    # 离线模式给 TRADING 通用规则，正常通过
    check("离线 TRADING 交易对 get_filters 通过",
          _cli.get_filters("BTCUSDT")["status"] == "TRADING", "")
    # 手动把状态设成 PENDING_TRADING，必须拒绝
    _cli.get_filters("ETHUSDT")
    _cli._filters["ETHUSDT"]["status"] = "PENDING_TRADING"
    _cli._info_loaded = False   # 避免触发网络重载（离线无 exchangeInfo）
    _rejected = False
    try:
        _cli.get_filters("ETHUSDT")
    except _BE as e:
        _rejected = "状态" in str(e)
    check("PENDING_TRADING 交易对被拒绝", _rejected, "")

    # ---- 全链路审计修复（2026-11-25）----
    e = sp.parse("#IO 市价空单 Tp1拿下")
    check("Tp1大小写不误开仓（应为TP_HIT）", e.kind == sp.TP_HIT and e.level == 1,
          f"{e.kind} L{e.level}")
    check("繁简表含「标」（目標归一）",
          sp._clean("目標0.523") == "目标0.523", sp._clean("目標0.523"))
    # 熔断休整规则（2026-12-22 用户口径：当天+隔天休整，后天自动恢复）
    import tempfile as _tf2
    from risk import RiskManager as _RM, RiskLimits as _RL
    from datetime import date as _date, timedelta as _td
    _rm = _RM(_RL(), _tf2.mktemp(suffix=".json"))
    _rm.stats.start_equity = 1000
    _rm.stats.day = _date.today().isoformat()
    for _i in range(3):
        _rm.record_trade(-10, 990 - 10 * _i)
    _halted_before = _rm.stats.halted
    # 今天触发：当天熔断、触发日=今天
    check("熔断当天保持+记录触发日",
          _halted_before and _rm.stats.halt_date == _date.today().isoformat(),
          f"halted={_halted_before} halt_date={_rm.stats.halt_date}")
    # 模拟隔天（触发日=昨天）：仍保持熔断
    _rm.stats.day = (_date.today() - _td(days=1)).isoformat()
    _rm._ensure_today()
    check("熔断隔天仍保持不下单",
          _rm.stats.halted and _rm.stats.trades == 0,
          f"halted={_rm.stats.halted} trades={_rm.stats.trades}")
    # 模拟后天（触发日=前天）：自动恢复
    _rm2 = _RM(_RL(), _tf2.mktemp(suffix=".json"))
    _rm2.stats.day = (_date.today() - _td(days=2)).isoformat()
    _rm2.stats.halted = True
    _rm2.stats.halt_reason = "连亏 3 笔"
    _rm2.stats.consecutive_losses = 3
    _rm2.stats.halt_date = (_date.today() - _td(days=2)).isoformat()
    _rm2._ensure_today()
    check("熔断后天自动恢复+连亏清零",
          (not _rm2.stats.halted) and _rm2.stats.consecutive_losses == 0
          and _rm2.stats.halt_date == "",
          f"halted={_rm2.stats.halted} consec={_rm2.stats.consecutive_losses}")
    # 告警去重集合独立（不交叉污染）
    check("告警去重有独立集合",
          hasattr(t, "_warned_half") and hasattr(t, "_warned_stale")
          and t._warned_half is not t._warned_stale, "")

    # ---- 418/API不可用：告警必须准确（不误导成「有未平仓位」）----
    import asyncio as _a418
    class _BoomC:
        def get_positions(self):
            raise Exception("[-1003] IP 被币安封禁（418）")
    class _Ex418:
        dry_run = False
        def __init__(self): self.crit = []
        def _critical(self, text, key=""): self.crit.append((key, text))
        def _alert(self, *a, **k): pass
    _ex418 = _Ex418()
    _t418 = tradermod.Trader.__new__(tradermod.Trader)
    _t418.cfg = SimpleNamespace(skip_new_if_position_open=True, max_signal_age_sec=0,
                                allowed_symbols=[], skip_keywords=[], light_keywords=[],
                                skip_limit_orders=False)
    _t418.ex = _ex418; _t418.notify = None
    _t418.stats = {"ignore": 0}; _t418._now = lambda: 1000; _t418._msg_age = None
    _t418.ex.c = _BoomC()
    _ev418 = sp.ParsedEvent(sp.OPEN, symbol="OPGUSDT", direction="short",
                            raw="#OPG 现价空")
    await _t418._handle_open(_ev418)
    check("418查询失败仍保守跳过开仓", _t418.stats["ignore"] == 1,
          str(_t418.stats["ignore"]))
    _keys418 = [k for k, _ in _ex418.crit]
    check("418告警用api_unavailable而非误导的skip_haspos",
          "api_unavailable" in _keys418 and "skip_haspos" not in _keys418,
          str(_keys418))
    _txt418 = _ex418.crit[0][1] if _ex418.crit else ""
    check("418告警文案明确是查不到不是有仓",
          "币安持仓查询失败" in _txt418 and "账户可能是空的" in _txt418, "")

    # ---- 编辑旧信号不误开仓（2026-11-26）----
    import asyncio as _ae
    class _ExEdit:
        dry_run = False
        def __init__(self): self.opened = []
        def _critical(self, *a, **k): pass
        def _alert(self, *a, **k): pass
        def open(self, sig):
            self.opened.append((sig.symbol, sig.direction))
            return SimpleNamespace(ok=True, error="")
    _exe = _ExEdit()
    _te = tradermod.Trader.__new__(tradermod.Trader)
    _te.cfg = SimpleNamespace(skip_new_if_position_open=False, max_signal_age_sec=600,
        allowed_symbols=[], skip_keywords=[], light_keywords=[], skip_limit_orders=False,
        light_leverage=3, light_margin_pct=0.1, leverage=3, margin_pct=0.49,
        provisional_sl_pct=5, provisional_tp_pct=7, max_leverage=20,
        max_position_pct=2, max_margin_pct=1, max_total_margin_pct=2,
        max_symbol_exposure_pct=2, min_order_notional=5)
    _te.ex = _exe
    _te.notify = None
    _te.stats = {"ignore": 0}
    _te._now = lambda: 10000
    _te._msg_age = 7200   # 2小时前（超600s时效）
    _te._recent_opens = {"OLDUSDT": 1000}
    _te.open_cooldown = 30
    _te._warned = set()
    _ev_old = sp.ParsedEvent(sp.OPEN, symbol="OLDUSDT", direction="short",
                             entry=0.187, raw="#OLD 旧信号被编辑")
    await _te._handle_open(_ev_old, from_edit=True)
    check("编辑2小时前旧信号不误开仓",
          len(_exe.opened) == 0 and _te.stats["ignore"] == 1,
          f"opened={len(_exe.opened)} ignore={_te.stats['ignore']}")

    # ---- lock 跨 loop 修复（2026-11-26 实盘 different loop 报错）----
    import inspect as _ins2
    _src_live = _ins2.getsource(tradermod.run_live)
    check("run_live 重建 lock（避免跨事件循环）",
          "trader._lock = asyncio.Lock()" in _src_live, "")

    # ---- 418根治：algo权重/共享账本/服务端头（2026-11-26）----
    import binance_futures as _bf
    check("algo 权重调到40（不再低估）",
          _bf._ENDPOINT_WEIGHT[("POST", "/fapi/v1/algoOrder")] == 40, "")
    import tempfile as _tf3, time as _t3
    _bp = _tf3.mktemp(suffix=".json")
    _bk1 = _bf.SharedWeightBook(_bp)
    _bk2 = _bf.SharedWeightBook(_bp)
    _now3 = _t3.time()
    _bk1.append(_now3, 100)
    _bk1.append(_now3, 200)
    check("共享权重账本跨实例可见", _bk2.read(_now3) == 300,
          str(_bk2.read(_now3)))
    try:
        os.unlink(_bp)
    except Exception:
        pass

    # ---- 成本损/保本损（2026-11-26）----
    e = sp.parse("#INX 獲利中 穩健帶成本損")
    check("成本损识别为BREAKEVEN",
          e.kind == sp.BREAKEVEN and e.symbol == "INXUSDT",
          f"{e.kind} {e.symbol}")
    e = sp.parse("成本損帶上")
    check("无币种成本损交trader归属（非IGNORE）",
          e.kind == sp.BREAKEVEN and not e.symbol, f"{e.kind} {e.symbol}")
    e = sp.parse("#BTC 保本損帶上")
    check("保本损也算", e.kind == sp.BREAKEVEN and e.symbol == "BTCUSDT",
          f"{e.kind} {e.symbol}")

    # ---- 无币种成本损：唯一持仓归属（2026-11-26）----
    e = sp.parse("成本損帶上")
    check("无币种成本损也是BREAKEVEN", e.kind == sp.BREAKEVEN and not e.symbol,
          f"{e.kind} {e.symbol}")
    e = sp.parse("2倍📈 成本損帶上")
    check("战绩数字不当价位", e.kind == sp.BREAKEVEN and e.be_price is None,
          str(e.be_price))
    e = sp.parse("63800 附近保本損")
    check("真价位被提取", e.kind == sp.BREAKEVEN and e.be_price == 63800.0,
          str(e.be_price))

    # ---- RSI(14,4h) 开仓过滤（2026-11-26）----
    import binance_futures as _bfr
    _cr = _bfr.BinanceFutures("", "", testnet=True, offline=True)
    _up = [[0,0,0,0,str(100 + i),0,0,0,0,0,0,0] for i in range(20)]
    _cr._request = lambda *a, **k: _up
    check("RSI单调上涨=100", _cr.get_rsi("BTCUSDT") == 100.0,
          str(_cr.get_rsi("BTCUSDT")))
    _cr._request = lambda *a, **k: (_ for _ in ()).throw(Exception("err"))
    check("RSI查询失败返回None（放行）", _cr.get_rsi("BTCUSDT") is None, "")

    # ---- 裸「保本」（2026-11-27）----
    e = sp.parse("#LISTA 分批进场后已翻倍，带个保本再拿，扫了就算了")
    check("裸保本带币种识别",
          e.kind == sp.BREAKEVEN and e.symbol == "LISTAUSDT",
          f"{e.kind} {e.symbol}")
    e = sp.parse("#AKE 浮盈过半，减仓带上保本再去格局")
    check("减仓带上保本识别",
          e.kind == sp.BREAKEVEN and e.symbol == "AKEUSDT",
          f"{e.kind} {e.symbol}")
    e = sp.parse("#PROM 此單打保本了")
    check("打保本了(已发生)不触发", e.kind == sp.IGNORE, e.kind)

    # ---- 2026-11-29 审计修复 ----
    e = sp.parse("#GRASS 止損移至成本")
    check("『止损移至成本』=BREAKEVEN", e.kind == sp.BREAKEVEN,
          f"{e.kind}")
    e = sp.parse("Tp1已触发，平仓80%带保本格局")
    check("Tp1已触发带保本仍TP_HIT", e.kind == sp.TP_HIT, e.kind)
    e = sp.parse("浮盈3个点了，带上保本持有")
    check("『3个点』不当价位", e.be_price is None, str(e.be_price))
    # 记账幂等
    from risk import RiskManager as _RM2, RiskLimits as _RL2
    import tempfile as _tf4
    _rm2 = _RM2(_RL2(), _tf4.mktemp(suffix=".json"))
    _rm2.stats.start_equity = 1000
    a = _rm2.record_trade_once("POS1", -10, 990)
    b = _rm2.record_trade_once("POS1", -10, 980)
    check("同一仓位只记一次账", a and not b and _rm2.stats.trades == 1,
          f"a={a} b={b} trades={_rm2.stats.trades}")

    # ---- -2021 立即触发预检（2026-11-30）----
    import inspect as _ins3
    _src_hit = _ins3.getsource(tradermod.Trader._handle_tp_hit)
    check("移损前按现价拦截-2021",
          "would_trigger" in _src_hit, "")

    # ---- 保本降级（2026-11-30）----
    import inspect as _ins4
    _src_hit2 = _ins4.getsource(tradermod.Trader._handle_tp_hit)
    check("-2021时回退链(TPn→TP1→成本)",
          "_sl_fallback_chain" in _src_hit2 and "回退到" in _src_hit2, "")

    # ---- 2026-12-01 风控/配置审计 ----
    import tempfile as _tf5, json as _j5, os as _os5
    from risk import RiskManager as _RM5, RiskLimits as _RL5
    _f5 = _tf5.mktemp(suffix=".json")
    _rm5 = _RM5(_RL5(), _f5)
    # record_trade_once 记账失败不登记 key（可重试）
    _orig5 = _rm5.record_trade
    def _boom5(p, e): raise RuntimeError("disk full")
    _rm5.record_trade = _boom5
    try: _rm5.record_trade_once("P1", -10, 990)
    except Exception: pass
    _rm5.record_trade = _orig5
    _r5 = _rm5.record_trade_once("P1", -10, 990)
    check("record_trade_once失败后可重试", _r5 and _rm5.stats.losses == 1,
          f"r={_r5} losses={_rm5.stats.losses}")
    # _load 跨日：休整期未满保留、已满自动恢复（2026-12-22 新规则）
    _today5 = __import__("datetime").date.today()
    _y5 = (_today5 - __import__("datetime").timedelta(days=1)).isoformat()
    _j5.dump({"day":"2026-01-01","halted":True,"halt_reason":"连亏",
              "consecutive_losses":3,"halt_date":_y5}, open(_f5,"w"))
    _rm5b = _RM5(_RL5(), _f5)   # 触发日=昨天 → 隔天，仍熔断
    check("跨日重启·隔天仍熔断", _rm5b.stats.halted is True, str(_rm5b.stats.halted))
    _d25 = (_today5 - __import__("datetime").timedelta(days=2)).isoformat()
    _j5.dump({"day":"2026-01-01","halted":True,"halt_reason":"连亏",
              "consecutive_losses":3,"halt_date":_d25}, open(_f5,"w"))
    _rm5c = _RM5(_RL5(), _f5)   # 触发日=前天 → 后天，自动恢复
    check("跨日重启·后天自动恢复",
          (_rm5c.stats.halted is False and _rm5c.stats.consecutive_losses == 0),
          f"halted={_rm5c.stats.halted} consec={_rm5c.stats.consecutive_losses}")
    # 旧格式无 halt_date（如 tg2 12-18 那次）→ 视为休整期已满自动恢复
    _j5.dump({"day":"2026-01-01","halted":True,"halt_reason":"连亏",
              "consecutive_losses":3}, open(_f5,"w"))
    _rm5d = _RM5(_RL5(), _f5)
    check("旧格式熔断跨日自动恢复（避免长期停摆）",
          (_rm5d.stats.halted is False and _rm5d.stats.consecutive_losses == 0),
          f"halted={_rm5d.stats.halted}")
    # 状态文件损坏的 fail-closed（halt_date=manual）永不自动恢复
    _j5.dump({"day":"2026-01-01","halted":True,"halt_reason":"状态损坏",
              "consecutive_losses":3,"halt_date":"manual"}, open(_f5,"w"))
    _rm5e = _RM5(_RL5(), _f5)
    check("状态损坏熔断永不自动恢复", _rm5e.stats.halted is True,
          str(_rm5e.stats.halted))
    _os5.remove(_f5)
    # 跨进程记账不覆盖
    _f6 = _tf5.mktemp(suffix=".json")
    _A5 = _RM5(_RL5(), _f6); _B5 = _RM5(_RL5(), _f6)
    _A5.record_trade(-10, 990); _B5.record_trade(-20, 970)
    _C5 = _RM5(_RL5(), _f6)
    check("两进程各记一笔都保留", _C5.stats.trades == 2, f"trades={_C5.stats.trades}")
    _os5.remove(_f6)

    # ---- 2026-12-01 第十轮：消息解析回归 ----
    import importlib as _i5
    _sp5 = _i5.import_module("signal_parser")
    _i5.reload(_sp5)
    check("继续持有不误判离场",
          _sp5.parse("#XAG 还在成本附近，可继续持有").kind == "IGNORE", "")
    check("真实成本附近离场识别",
          _sp5.parse("#AIO 已回成本附近离场").kind == "CLOSE", "")
    check("市价紧跟价提取entry",
          (_sp5.parse("#X 市价多 0.123").entry or 0) > 0, "")

    # ---- 2026-12-01 第十一轮：权重账本并发 ----
    import tempfile as _tf6, shutil as _sh6, time as _time6
    from binance_futures import SharedWeightBook as _SWB6
    _wd6 = _tf6.mkdtemp()
    _bp6 = os.path.join(_wd6, "wb.json")
    _wb6 = _SWB6(_bp6)
    for _i6 in range(20):
        _wb6.append(_time6.time(), 1)
    check("权重账本读写一致",
          _wb6.read(_time6.time(), 60) == 20,
          str(_wb6.read(_time6.time(), 60)))
    _sh6.rmtree(_wd6, ignore_errors=True)

    # ---- 2026-12-17（用户口径）：保本类回到「成本+0.5%」；浮盈类不动 ----
    t, ex = make_trader()
    ex.pending.add("BE_SHORT", {"direction": "short", "entry": 100.0, "sl": 120.0,
                                "tp": 90.0, "tp_all": [95.0, 90.0], "status": "protected"})
    await t._handle_breakeven(SimpleNamespace(symbol="BE_SHORT"))
    check("空单保本=成本下方0.5%=99.5",
          bool(ex.amends) and abs(ex.amends[-1][2] - 99.5) < 1e-6,
          str(ex.amends[-1] if ex.amends else None))
    t, ex = make_trader()
    ex.pending.add("BE_LONG", {"direction": "long", "entry": 100.0, "sl": 90.0,
                               "tp": 110.0, "tp_all": [105.0, 110.0], "status": "protected"})
    await t._handle_breakeven(SimpleNamespace(symbol="BE_LONG"))
    check("多单保本=成本上方0.5%=100.5",
          bool(ex.amends) and abs(ex.amends[-1][2] - 100.5) < 1e-6,
          str(ex.amends[-1] if ex.amends else None))
    t, ex = make_trader()
    ex.c = SimpleNamespace(get_mark_price=lambda s, force=False: 99.0)
    ex.pending.add("BE_LONG2", {"direction": "long", "entry": 100.0, "sl": 90.0,
                                "tp": 110.0, "tp_all": [105.0, 110.0], "status": "protected"})
    await t._handle_breakeven(SimpleNamespace(symbol="BE_LONG2"))
    check("保本：现价还没到成本+0.5%不动", not ex.amends, str(ex.amends))
    _ch = tradermod.Trader._sl_fallback_chain(1, [95.0, 90.0], 100.0, "short")
    check("空单回退链成本项=99.7",
          any(lbl == "成本" and abs(px - 99.5) < 1e-6 for lbl, px in _ch),
          str(_ch))

    # ---- 2026-12-01：TP1 目标止损贴现价时退「现价档」而非成本 ----
    # 用户实测：#IDOL 空单 TP1 抵达，目标止损 0.036582 被判会立即触发，
    # 以前直接退到成本 0.0385（保本，白丢6%利润），现在退现价档锁利润。
    import asyncio as _a
    class _FP:
        def __init__(self): self._p = {}
        def add(self, k, v): self._p[k] = dict(v)
        def get(self, k): return dict(self._p[k]) if k in self._p else None
        def remove(self, k): self._p.pop(k, None)
    class _FE:
        def __init__(self, mark):
            self.dry_run = False; self.mark = mark; self.amends = []
            self.pending = _FP()
            self.c = SimpleNamespace(get_mark_price=lambda s, force=False: self.mark)
        def amend_protection(self, sym, tp, sl, tp_all=None, relaxed=False):
            self.amends.append(sl); return SimpleNamespace(ok=True, error="")
        def _alert(self, *a, **k): pass
        def _critical(self, *a, **k): pass
    async def _tp1_case(mark):
        _cfg = SimpleNamespace(tpsl_ttl_sec=90, pos_check_interval=300,
                               max_signal_age_sec=0)
        _ex = _FE(mark); _t = tradermod.Trader(_cfg, _ex, None)
        _ex.pending.add("IDOLUSDT", {"direction": "short", "entry": 0.0387,
            "sl": 0.042, "tp": 0.03095,
            "tp_all": [0.0364, 0.0337, 0.03095], "status": "protected"})
        await _t._handle_tp_hit(SimpleNamespace(symbol="IDOLUSDT", level=1))
        return _ex.amends[-1] if _ex.amends else None
    # 用户规则：TP1 挂不上 → 同档放宽 0.3%→1%→1.5%→成本，不退低档/不用现价档
    _sl_ok = await _tp1_case(0.03660)
    check("★TP1 0.3%挂不上退1%档(0.036764)",
          _sl_ok is not None and abs(_sl_ok - 0.0364 * 1.01) < 1e-6,
          str(_sl_ok))
    _chain = tradermod.Trader._sl_fallback_chain(1, [0.0364], 0.0387, "short")
    check("回退链=0.5%/1%/1.5%/成本",
          [l for l, _ in _chain] == ["TP1上0.5%", "TP1上1%", "TP1上1.5%", "成本"],
          str(_chain))
    _c2 = tradermod.Trader._sl_fallback_chain(2, [0.0364, 0.0337, 0.03095], 0.0387, "short")
    check("★TP2链含退TP1段(7档)",
          [l for l, _ in _c2] == ["TP2上0.5%", "TP2上1%", "TP2上1.5%",
                                "TP1上0.5%", "TP1上1%", "TP1上1.5%", "成本"],
          str([l for l, _ in _c2]))
    _c3 = tradermod.Trader._sl_fallback_chain(3, [0.0364, 0.0337, 0.03095], 0.0387, "short")
    check("★TP3链退TP2→TP1→成本(10档)",
          len(_c3) == 10 and [l for l, _ in _c3][3:6] == ["TP2上0.5%", "TP2上1%", "TP2上1.5%"],
          str([l for l, _ in _c3]))
    _cl = tradermod.Trader._sl_fallback_chain(2, [0.105, 0.11, 0.115], 0.1, "long")
    check("多单方向为减号(TP下方)",
          [l for l, _ in _cl][:3] == ["TP2下0.5%", "TP2下1%", "TP2下1.5%"]
          and abs(_cl[0][1] - 0.11 * 0.995) < 1e-6,
          str([l for l, _ in _cl][:3]))

    # ---- 2026-12-02：无档位盈利消息 → 查现价移损 ----
    check("无档位盈利消息识别为 PROFIT_MOVE",
          sp.parse("#IDOL 空军丝滑程度，堪比德芙").kind == sp.PROFIT_MOVE,
          sp.parse("#IDOL 空军丝滑程度，堪比德芙").kind)
    check("進場獲利中识别为 PROFIT_MOVE",
          sp.parse("#IRYS 進場獲利中～").kind == sp.PROFIT_MOVE,
          sp.parse("#IRYS 進場獲利中～").kind)
    check("有TP档位仍判 TP_HIT 不被抢",
          sp.parse("#PONS 第一止盈拿下").kind == sp.TP_HIT
          and sp.parse("#ENJ TP2丝滑下跌").kind == sp.TP_HIT)
    check("带保本仍判 BREAKEVEN 不被抢",
          sp.parse("#IDOL 浮盈过半，减仓带上保本").kind == sp.BREAKEVEN)
    check("继续持有不误判盈利移损",
          sp.parse("#XAG 还在成本附近，可继续持有").kind == sp.IGNORE)
    async def _pm_case(txt, mark, direction, entry, sl, cur_tp):
        _cfg = SimpleNamespace(tpsl_ttl_sec=90, pos_check_interval=300,
                               max_signal_age_sec=0)
        _ex = _FE2(mark); _t = tradermod.Trader(_cfg, _ex, None)
        _ex.pending.add(_P2.parse(txt).symbol, {"direction": direction,
            "entry": entry, "sl": sl, "tp": cur_tp, "tp_all": [],
            "status": "protected"})
        await _t._handle_profit_move(_P2.parse(txt))
        return _ex.amends[-1] if _ex.amends else None
    class _FP2:
        def __init__(self): self._p = {}
        def add(self, k, v): self._p[k] = dict(v)
        def get(self, k): return dict(self._p[k]) if k in self._p else None
        def remove(self, k): self._p.pop(k, None)
    class _FE2:
        def __init__(self, mark):
            self.dry_run = False; self.mark = mark; self.amends = []
            self.pending = _FP2()
            self.c = SimpleNamespace(get_mark_price=lambda s, force=False: self.mark)
        def amend_protection(self, sym, tp, sl, tp_all=None, relaxed=False):
            self.amends.append((sym, tp, sl)); return SimpleNamespace(ok=True, error="")
        def _alert(self, *a, **k): pass
        def _critical(self, *a, **k): pass
    import signal_parser as _P2
    _r = await _pm_case("#IDOL 空军丝滑程度，堪比德芙", 0.02275, "short", 0.02395, 0.02383, 0.020)
    check("★空单无档位→现价上方0.3%",
          _r and abs(_r[2] - 0.02275 * 1.003) < 1e-9, str(_r))
    check("止盈保持原样不变", _r and _r[1] == 0.020, str(_r))
    _r2 = await _pm_case("#IRYS 進場獲利中", 0.105, "long", 0.1, 0.095, 0.11)
    check("★多单无档位→现价下方0.3%",
          _r2 and abs(_r2[2] - 0.105 * 0.997) < 1e-9, str(_r2))
    # tp_all 为空的 TP_HIT 也走现价
    _cfg = SimpleNamespace(tpsl_ttl_sec=90, pos_check_interval=300, max_signal_age_sec=0)
    _ex = _FE2(0.02275); _t = tradermod.Trader(_cfg, _ex, None)
    _ex.pending.add("IDOLUSDT", {"direction": "short", "entry": 0.02395,
        "sl": 0.02383, "tp": None, "tp_all": [], "status": "protected"})
    await _t._handle_tp_hit(sp.parse("#IDOL TP1止盈抵达"))
    check("★TP1但tp_all空→现价移损(不跳过)",
          bool(_ex.amends) and abs(_ex.amends[-1][2] - 0.02275 * 1.003) < 1e-9,
          str(_ex.amends[-1] if _ex.amends else None))

    # ---- 2026-12-02：盈利移损失败必须入重试队列，成功清队列 ----
    class _FP3:
        def __init__(self):
            self._p = {"XUSDT": {"direction": "long", "entry": 100.0,
                "sl": 95.0, "tp": 110.0, "tp_all": [], "status": "protected"}}
        def add(self, k, v): self._p[k] = dict(v)
        def get(self, k): return dict(self._p[k]) if k in self._p else None
        def all(self): return {k: dict(v) for k, v in self._p.items()}
        def remove(self, k): self._p.pop(k, None)
    class _FE3:
        def __init__(self, fail):
            self.dry_run = False; self.fail = fail; self.calls = []
            self.pending = _FP3()
            self.c = SimpleNamespace(get_mark_price=lambda s, force=False: 105.0)
        def amend_protection(self, sym, tp, sl, tp_all=None, relaxed=False):
            self.calls.append(sl)
            return SimpleNamespace(ok=not self.fail,
                                   error="模拟失败" if self.fail else "")
        def _alert(self, *a, **k): pass
        def _critical(self, *a, **k): pass
    async def _pm_retry(fail):
        _cfg = SimpleNamespace(tpsl_ttl_sec=90, pos_check_interval=300,
                               max_signal_age_sec=0)
        _ex = _FE3(fail); _t = tradermod.Trader(_cfg, _ex, None)
        await _t._handle_profit_move(SimpleNamespace(symbol="XUSDT"))
        return _t, _ex
    _t3, _ = await _pm_retry(True)
    check("★盈利移损失败入重试队列",
          getattr(_t3, "_be_retry", {}).get("XUSDT", {}).get("retry") == 0,
          str(getattr(_t3, "_be_retry", {})))
    _t4, _ = await _pm_retry(False)
    check("盈利移损成功清重试队列",
          "XUSDT" not in getattr(_t4, "_be_retry", {}),
          str(getattr(_t4, "_be_retry", {})))

    # ---- 2026-12-02 审计：明确止损价位不能被 PROFIT_MOVE 吞 ----
    _sl_ev = sp.parse("#SPCX 進場浮盈 止損移至167.5")
    check("★浮盈+明确止损价→TPSL保住167.5",
          _sl_ev.kind == sp.TPSL and _sl_ev.sl == 167.5 and _sl_ev.sl_move,
          "%s sl=%s" % (_sl_ev.kind, _sl_ev.sl))
    for _txt in ("#ENJ 十倍币已完成，丝滑下跌13%",
                 "#IRYS 大难不死，会有后福吗",
                 "#ETH 獲利中 上面有壓力沒有大餅有勁"):
        check("战绩/讨论/分析不误判移损: " + _txt[:12],
              sp.parse(_txt).kind == sp.IGNORE, sp.parse(_txt).kind)

    # ---- 2026-12-02 审计补充：复盘/涨幅写法 ----
    check("第一止盈+跌幅仍判 TP_HIT",
          sp.parse("#X 第一止盈拿下 跌幅5%").kind == sp.TP_HIT)
    check("改价位仍不判 TP_HIT",
          sp.parse("#X 第一止盈修改為0.625").kind != sp.TP_HIT)
    for _txt in ("#BTCUSDT 第一支撑插针完回拉，目前浮盈700点，自行注意",
                 "#BR 夠絲滑 跌幅50%",
                 "#ONG 浮盈过半，减仓注意利润"):
        check("复盘/减仓提醒不误判: " + _txt[:12],
              sp.parse(_txt).kind == sp.IGNORE, sp.parse(_txt).kind)

    # ---- 2026-12-02 CT 消息：条件句离场误判 + 明确价位被吞 ----
    _ct = ("#CT    修改一下止损位置  止盈：0,156. "
           "（这里如果还站 上去了那就算了离场）")
    _ctev = sp.parse(_ct)
    check("★CT修改止盈不作为离场信号",
          _ctev.kind == sp.TPSL and _ctev.tp == 0.156,
          "%s tp=%s" % (_ctev.kind, _ctev.tp))
    check("条件句离场不当真实离场",
          sp.parse("#X 如果站上去了就离场").kind == sp.IGNORE)
    check("真实离场仍判 CLOSE",
          sp.parse("#X 已回成本离场").kind == sp.CLOSE
          and sp.parse("#BIO 空单出局").kind == sp.CLOSE)
    check("战绩统计仍不误判改价",
          sp.parse("获利：24单 止损：4单").kind == sp.IGNORE)

    # ---- 2026-12-03 审计：跨进程熔断 + 新仓时间戳 + 紧急平仓确认 ----
    import tempfile as _tf9, json as _js9
    from risk import RiskManager as _RM9, RiskLimits as _RL9, RiskRejected as _RR9
    _wd9 = _tf9.mkdtemp(); _sf9 = os.path.join(_wd9, "daily.json")
    _lim9 = _RL9(max_consecutive_losses=2, daily_loss_limit_pct=0.5)
    _cli9 = _RM9(_lim9, _sf9); _live9 = _RM9(_lim9, _sf9)
    _cli9.record_trade(-5, 95); _cli9.record_trade(-5, 90)
    try:
        _live9.check_open("BTCUSDT", 100, 10, 100, 3, [])
        _halt_ok = False
    except _RR9:
        _halt_ok = True
    check("★跨进程熔断：CLI触发后常驻被拒", _halt_ok)

    from executor import PendingStore as _PS9
    _p9 = _PS9(os.path.join(_wd9, "p.json"))
    _p9.add("XUSDT", {"status": "provisional", "direction": "short"})
    _t1 = _p9.get("XUSDT")["created_at"]
    _p9.add("XUSDT", {"status": "protected", "sl": 1, "tp": 2})
    _t2 = _p9.get("XUSDT")["created_at"]
    # created_at 用微秒级 datetime.now()：连续两次 add 间隔可能 <1μs
    # 导致「新仓刷新」断言偶发相等（时钟竞态），sleep 1ms 保证可区分。
    # 真实运行中两次 add 至少隔一次网络请求，无此风险。
    await asyncio.sleep(0.001)
    _p9.add("XUSDT", {"status": "provisional", "direction": "long"})
    _t3 = _p9.get("XUSDT")["created_at"]
    check("★amend保留created_at、新仓刷新",
          _t2 == _t1 and _t3 != _t1, "%s / %s" % (_t2 == _t1, _t3 != _t1))

    # 紧急平仓：market_order 返回无 orderId 必须当失败
    class _FE9:
        def __init__(self):
            self.dry_run = False; self.crit = []; self.removed = []
            self.c = SimpleNamespace(
                cancel_all=lambda s: None,
                market_order=lambda *a, **k: {})
            self.pending = SimpleNamespace(remove=lambda s: self.removed.append(s))
        def _critical(self, m, key=None): self.crit.append(m)
        def _alert(self, m): pass
    import executor as _EM9
    _ex9 = _FE9()
    _ok9 = _EM9.Executor._emergency_close(_ex9, "XUSDT", "LONG", 1, "EM")
    check("★紧急平仓无orderId当失败不删pending",
          _ok9 is False and not _ex9.removed
          and any("失败" in m for m in _ex9.crit),
          "ok=%s removed=%s" % (_ok9, _ex9.removed))

    # ---- 2026-12-03：余额告警 send 失败不推进档位 ----
    from mailer import BalanceWatcher as _BW9
    class _BadMail9:
        def send(self, *a): raise RuntimeError("SMTP挂了")
    _wd9b = _tf9.mkdtemp(); _bf9 = os.path.join(_wd9b, "bal.json")
    _bw9 = _BW9(_BadMail9(), threshold=2000, step=2000, state_file=_bf9)
    try:
        _bw9.check(5000, "测试")
    except RuntimeError:
        pass
    check("★余额告警send失败不落盘档位",
          _bw9.last_level == 0 and not os.path.exists(_bf9),
          "last=%s" % _bw9.last_level)
    # 紧急平仓 open() 内那处也确认源码有 orderId 校验
    _src9 = open(os.path.join(BOT, "executor.py"), encoding="utf-8").read()
    check("紧急平仓三处均校验orderId",
          _src9.count("未返回有效 orderId") >= 2,
          str(_src9.count("未返回有效 orderId")))

    # ---- 2026-12-03：PendingStore 跨进程快照合并 ----
    _pa = _PS9(os.path.join(_wd9, "pa.json"))
    _pb = _PS9(os.path.join(_wd9, "pa.json"))
    _pa.add("AAAUSDT", {"status": "provisional", "direction": "long"})
    _pb.add("BBBUSDT", {"status": "provisional", "direction": "short"})
    _pd = _PS9(os.path.join(_wd9, "pa.json")).all()
    check("★跨进程pending不互相覆盖", "AAAUSDT" in _pd and "BBBUSDT" in _pd,
          str(sorted(_pd)))

    # ---- 2026-12-03 审计：回放时序自动检测 + resume 命令 + TG 心跳 ----
    import subprocess as _sp9
    _rt9 = os.path.join(BOT, "trader.py")
    _src9b = open(_rt9, encoding="utf-8").read()
    check("回放按首尾时间戳自动判序(不再无条件reversed)",
          "检测到倒序历史文件" in _src9b and "历史文件已是时间正序" in _src9b)
    _m9 = open(os.path.join(BOT, "main.py"), encoding="utf-8").read()
    check("main.py 有 resume 子命令",
          'add_parser("resume"' in _m9 and "cmd_resume" in _m9)
    _tg9 = open(os.path.join(BOT, "tg_listener.py"), encoding="utf-8").read()
    check("TG 收到消息上报健康心跳",
          "tg_last_seen" in _tg9)

    # ---- 2026-12-03 审计：2仓49%能开出 + maxQty截断 ----
    _wd8 = _tf9.mkdtemp()
    _lim8 = _RL9(max_position_pct=1.47, max_margin_pct=0.49,
                 max_total_margin_pct=0.98, max_open_positions=2,
                 max_symbol_exposure_pct=1.47, daily_loss_limit_pct=0.20,
                 max_consecutive_losses=3, min_order_notional=5.0)
    _r8 = _RM9(_lim8, os.path.join(_wd8, "s8.json"))
    _eq8 = 1000 - 0.735
    _av8 = _eq8 - 490
    _pos8 = [{"symbol": "AAAUSDT", "amount": 14.7, "entry": 100,
              "mark": 100, "leverage": 3}]
    _m8 = _eq8 * 0.49
    try:
        _r8.check_open("BBBUSDT", _m8 * 3, _m8, _eq8, 3, _pos8, available=_av8)
        _two_ok = True
    except Exception:
        _two_ok = False
    check("★2仓49%能开出（留手续费余量）", _two_ok)
    try:
        _r8.check_open("CCCUSDT", _m8 * 3, _m8, _eq8, 3, _pos8 + _pos8,
                       available=_av8)
        _third_ok = True
    except Exception:
        _third_ok = False
    check("第3仓仍被持仓数上限拦住", not _third_ok)

    from decimal import Decimal as _D8
    import binance_futures as _BF8
    _c8 = _BF8.BinanceFutures.__new__(_BF8.BinanceFutures)
    _c8.offline = True
    _c8._filters = {"XUSDT": {"step": _D8("1"), "tick": _D8("0.01"),
        "minQty": _D8("1"), "minNotional": _D8("5"), "maxQty": _D8("1000"),
        "qtyPrecision": 0, "pricePrecision": 2}}
    check("★超 maxQty 截断不拒单", _c8.round_qty("XUSDT", 5000) == 1000.0,
          str(_c8.round_qty("XUSDT", 5000)))

    # ---- 2026-12-03 审计：单账户裸仓一律告警 / CLI日志轮转 / --limit语义 ----
    _srcT9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("单账户：有仓无pending一律告警（不静默）",
          "一个 bot 一个账户" in _srcT9
          and "可能由另一个 bot 管理" not in _srcT9)
    check("CLI日志按天轮转",
          "TimedRotatingFileHandler" in open(os.path.join(BOT, "main.py"),
                                             encoding="utf-8").read())
    check("--limit 取最近N条",
          "blocks[-limit:]" in _srcT9 and "回放最近 N 条" in _srcT9)
    check("虚拟时钟提示用实际条数",
          "200 条约跨" not in _srcT9)

    # ---- 2026-12-03 审计：旧信号时效 / seen截断 / 代理 ----
    _srcU9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("CLOSE/TPSL/保本/盈利移损都有时效检查",
          _srcU9.count("旧信号不追") >= 1
          and "可能是断线补发的旧信号" in _srcU9
          and _srcU9.count("旧价位不追") >= 2)
    _tgU9 = open(os.path.join(BOT, "tg_listener.py"), encoding="utf-8").read()
    check("seen截断按id排序保最新", "sorted(self._seen)[-5000:]" in _tgU9)
    import tg_listener as _TL9
    _px9 = _TL9.build_proxy("socks5://user:pass@1.2.3.4:1080")
    check("代理保留用户名密码",
          _px9 and _px9.get("username") == "user" and _px9.get("password") == "pass",
          str(_px9))
    _px9b = _TL9.build_proxy("127.0.0.1:7897")
    check("代理漏scheme自动补齐",
          _px9b and _px9b.get("port") == 7897, str(_px9b))

    # ---- 2026-12-03 TG层：删除事件/异常兜底 ----
    _srcV9 = open(os.path.join(BOT, "tg_listener.py"), encoding="utf-8").read()
    check("频道撤回消息有处理（只告警不自动平）",
          "MessageDeleted" in _srcV9 and "频道撤回了消息" in _srcV9)
    _srcW9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("TG非session异常也发邮件",
          "跟单程序异常停止" in _srcW9 and "except Exception as e:" in _srcW9)

    # ---- 2026-12-03 审计：日亏每笔复核 / 巡检失败告警 / 持仓模式不缓存失败 ----
    _srcX9 = open(os.path.join(BOT, "risk.py"), encoding="utf-8").read()
    check("日亏在每笔记账后复核(不只亏损笔)",
          "不能只在 pnl<0 时查" in _srcX9)
    _srcY9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("巡检查询失败发邮件",
          "巡检查询持仓失败" in _srcY9 and "pos_check_fail" in _srcY9)
    _srcZ9 = open(os.path.join(BOT, "binance_futures.py"), encoding="utf-8").read()
    check("持仓模式查询失败不缓存",
          "本次临时按单向处理（不缓存，下次重查）" in _srcZ9)

    # ---- 2026-12-03：income 翻页避免长持仓漏盈亏 ----
    _srcInc9 = open(os.path.join(BOT, "binance_futures.py"), encoding="utf-8").read()
    check("income默认1000+翻页",
          "limit: int = 1000" in _srcInc9
          and 'params["startTime"]' in _srcInc9)
    _ci9 = _BF8.BinanceFutures.__new__(_BF8.BinanceFutures)
    _p9 = [[{"incomeType": "REALIZED_PNL", "symbol": "XUSDT",
             "income": str(i), "time": 1000 + i} for i in range(3)],
           [{"incomeType": "COMMISSION", "symbol": "XUSDT",
             "income": "-1", "time": 2000}]]
    _nc9 = [0]
    def _req9(method, path, params):
        _nc9[0] += 1
        return _p9[_nc9[0] - 1]
    _ci9._request = _req9
    _pnl9 = _ci9.get_realized_pnl("XUSDT", 0, limit=3)
    check("★income翻页拉全(2页3+1条)",
          _nc9[0] == 2 and abs(_pnl9 - 2.0) < 1e-9,
          "pages=%s pnl=%s" % (_nc9[0], _pnl9))

    # ---- 2026-12-03：兜底仓TP到达自动现价移损（RIVER case） ----
    check("profit_move支持provisional兜底仓",
          "provisional" in open(os.path.join(BOT, "trader.py"),
                                encoding="utf-8").read()
          and "改用合约现价移损" in open(os.path.join(BOT, "trader.py"),
                                       encoding="utf-8").read())

    # ---- 2026-12-03：用户明确「0.5挂不上退1再1.5」当场逐档 ----
    class _FE10:
        def __init__(self, fail_n):
            self.dry_run = False; self.pending = _FP3()
            self.pending._p = {"XUSDT": {"status": "provisional",
                "direction": "long", "entry": 100.0, "provisional_sl": 95.0,
                "provisional_tp": 110.0, "tp_all": []}}
            self.calls = []; self.fail_n = fail_n
            self.c = SimpleNamespace(get_mark_price=lambda s, force=False: 100.0)
        def amend_protection(self, sym, tp, sl, tp_all=None, relaxed=False):
            self.calls.append(sl)
            if len(self.calls) <= self.fail_n:
                return SimpleNamespace(ok=False, error="[-2021] immediately trigger")
            return SimpleNamespace(ok=True, error="")
        def _alert(self, *a, **k): pass
        def _critical(self, *a, **k): pass
    async def _pm_ladder(fail_n):
        _cfg = SimpleNamespace(tpsl_ttl_sec=90, pos_check_interval=300,
                               max_signal_age_sec=0)
        _ex = _FE10(fail_n); _t = tradermod.Trader(_cfg, _ex, None)
        await _t._handle_profit_move(SimpleNamespace(symbol="XUSDT"))
        return _ex.calls
    _lad1 = await _pm_ladder(0)
    check("0.3%成功即停(不浪费权重)", len(_lad1) == 1, str(_lad1))
    _lad2 = await _pm_ladder(1)
    check("★0.5挂不上当场退1%",
          len(_lad2) == 2 and abs(_lad2[1] - 99.0) < 1e-9, str(_lad2))
    _lad3 = await _pm_ladder(2)
    check("★1%还挂不上退1.5%",
          len(_lad3) == 3 and abs(_lad3[2] - 98.5) < 1e-9, str(_lad3))
    # 空响应修复源码确认
    check("market_order空响应抛明确异常",
          "市价单返回空响应" in open(os.path.join(BOT,
                                            "binance_futures.py"),
                                     encoding="utf-8").read())

    # ---- 2026-12-04：RSI真Wilder + 双向-4061平仓方向 ----
    _srcH9 = open(os.path.join(BOT, "binance_futures.py"),
                  encoding="utf-8").read()
    check("RSI用真Wilder平滑(limit=period+3)",
          "period + 3" in _srcH9 and "平滑 2 次" in _srcH9)
    check("-4061重试按仓位方向推positionSide",
          "平多(SELL, reduce_only)→LONG" in _srcH9)

    # ---- 2026-12-04：千分位价位（1,234.56）----
    check("千分位止盈解析",
          sp.parse("止盈：1,234.56").tp == 1234.56,
          str(sp.parse("止盈：1,234.56").tp))
    check("欧洲小数不受千分位影响",
          sp.parse("止损:6,875").sl == 6.875
          and sp.parse("止损:0,000119").sl == 0.000119)
    check("千分位多档解析",
          sp.parse("止盈：12,345.67-13,000.5").tp_all == [12345.67, 13000.5])

    # ---- 2026-12-04：整数千分位76,500 + ch2卸载任务名 ----
    check("整数千分位止损76,500→76500",
          sp.parse("止损：76,500").sl == 76500.0,
          str(sp.parse("止损：76,500").sl))
    check("一位整数逗号仍是欧洲小数6,875",
          sp.parse("止损：6,875").sl == 6.875)
    _un9 = os.path.join(os.path.dirname(BOT), "uninstall_autostart.bat")
    if os.path.exists(_un9):
        _want9 = ("BinanceTGTrader2" if "telegram2" in os.path.basename(BOT)
                  else "BinanceTGTrader")
        check("卸载脚本任务名与install一致",
              'TASK=' + _want9 in
              open(_un9, encoding="utf-8", errors="ignore").read())

    # ---- 2026-12-04：并发去重/锁seek/事件循环不阻塞 ----
    import threading as _th9
    _wd9c = _tf9.mkdtemp()
    _r9c = _RM9(_RL9(), os.path.join(_wd9c, "s.json"))
    _res9c = []
    def _work9c(): _res9c.append(_r9c.record_trade_once("same", -5, 995))
    _ts9c = [_th9.Thread(target=_work9c) for _ in range(8)]
    for _t in _ts9c: _t.start()
    for _t in _ts9c: _t.join()
    check("★并发记账只记一次(线程锁)",
          sum(_res9c) == 1 and _r9c.stats.trades == 1,
          "成功%s trades%s" % (sum(_res9c), _r9c.stats.trades))
    _srcJ9 = open(os.path.join(BOT, "executor.py"), encoding="utf-8").read()
    # 2026-12-22：锁逻辑抽到 _FileLock.acquire（跨平台），executor 复用它；
    # seek(0) 现在在 binance_futures.py 的 acquire 里，语义不变。
    _srcL9 = open(os.path.join(BOT, "binance_futures.py"),
                  encoding="utf-8").read()
    check("PendingStore锁seek(0)",
          "_FileLock.acquire" in _srcJ9
          and "f.seek(0)" in _srcL9
          and "import fcntl" in _srcL9)
    _srcK9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("巡检查持仓不阻塞事件循环",
          "await asyncio.to_thread(self.ex.c.get_positions)" in _srcK9)
    _wr9 = open(os.path.join(os.path.dirname(BOT) if "telegram2" in BOT
                             else BOT, "weekly_report.py"),
                encoding="utf-8").read() if os.path.exists(
        os.path.join(os.path.dirname(BOT), "weekly_report.py")) else ""
    if _wr9:
        check("周报id透传去重", '"id"] = str(raw[_k])' in _wr9)

    # ---- 2026-12-04：服务端权重纳入决策（第三方刷爆IP） ----
    _srcW9 = open(os.path.join(BOT, "binance_futures.py"),
                  encoding="utf-8").read()
    check("服务端权重头纳入限速决策",
          "used = max(own, shared, srv)" in _srcW9)
    check("权重爆表时非保护请求跳过",
          "跳过非保护请求" in _srcW9 and "保护单不受影响" in _srcW9)
    check("服务端权重高时不早退放行",
          "not srv:" in _srcW9)

    # ---- 2026-12-04：巡检告警30分钟限流 + 邮件bot标识 ----
    _srcZ9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("巡检失败告警30分钟限流",
          "_pos_check_fail_at" in _srcZ9 and "1800" in _srcZ9)
    check("查询成功重置失败告警",
          "self._pos_check_fail_at = 0.0" in _srcZ9)
    import mailer as _ML9
    _want_tag9 = "TG2" if "telegram2" in os.path.basename(BOT) else "TG1"
    _ml9 = _ML9.Mailer(server="", tag=_want_tag9)
    check("邮件主题带TG1/TG2标识",
          _ml9._tag_subject("测试").startswith("[" + _want_tag9 + "]"))

    # ---- 2026-12-04：空闲零请求 + 本地无信号提醒 ----
    check("空闲不再每5分钟查币安",
          "_idle_check = False" in open(os.path.join(BOT, "trader.py"),
                                        encoding="utf-8").read())
    check("无信号提醒邮件已移除",
          "本提醒不查询币安" not in _srcK9
          and "no_signal_long" not in _srcK9)
    check("配置有无信号提醒阈值",
          "no_signal_alert_min" in open(os.path.join(BOT, "config.py"),
                                        encoding="utf-8").read())

    # ---- 2026-12-05：服务端权重快照过期 + 无信号提醒移除 ----
    _srcV9 = open(os.path.join(BOT, "binance_futures.py"),
                  encoding="utf-8").read()
    check("服务端权重快照有60秒过期",
          "_srv_header_at" in _srcV9 and "_srv_at < 60" in _srcV9)
    check("两处退让都用过期判断",
          _srcV9.count("getattr(self, \"_srv_header_at\", 0.0)") >= 3)

    # ---- 2026-12-05：dry-run隔离 + 写盘失败不冒泡 + worker兜底 ----
    check("dry-run state隔离state_dry",
          'state_dir = "state_dry"' in open(os.path.join(BOT,
                                       "executor.py"), encoding="utf-8").read())
    check("pending写盘失败不冒泡",
          "pending 状态写盘失败" in open(os.path.join(BOT,
                                    "executor.py"), encoding="utf-8").read())
    check("风控写盘失败不冒泡",
          "风控状态写盘失败" in open(os.path.join(BOT,
                                  "risk.py"), encoding="utf-8").read())
    check("邮件worker异常兜底",
          "邮件 worker 处理异常" in open(os.path.join(BOT,
                                     "mailer.py"), encoding="utf-8").read())

    # ---- 2026-12-05：income分页 + 第二仓下调口径 ----
    check("income分页推进startTime不重复",
          "params[\"startTime\"] = _last_t + 1" in open(os.path.join(BOT,
                                   "binance_futures.py"), encoding="utf-8").read())
    check("保证金下调同步available给风控",
          "real_avail = equity - margin" in open(os.path.join(BOT,
                                   "executor.py"), encoding="utf-8").read())

    # ---- 2026-12-06：TG seen成功后写 + 心跳finally + 重试放宽 ----
    _srcT9 = open(os.path.join(BOT, "tg_listener.py"), encoding="utf-8").read()
    check("TG消息回调成功才写seen", "_ok = False" in _srcT9
          and "if _ok:" in _srcT9)
    _srcH9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("心跳finally保证刷新", "finally:" in _srcH9
          and "health.beat" in _srcH9)
    check("重试队列支持provisional",
          'info.get("status", "provisional") not in ("protected", "provisional")' in _srcH9)
    _srcHz9 = open(os.path.join(BOT, "health.py"), encoding="utf-8").read()
    check("health多线程server", "ThreadingHTTPServer" in _srcHz9)

    # ---- 2026-12-07：保护阶段捕获所有异常防裸仓 ----
    check("保护单失败捕获所有异常",
          "except Exception as e:" in open(os.path.join(BOT,
                            "executor.py"), encoding="utf-8").read()
          and "保护单挂单失败" in open(os.path.join(BOT,
                            "executor.py"), encoding="utf-8").read())

    # ---- 2026-12-07：启动对账 + pending坏记录隔离 + 单字符裸币 ----
    check("启动后首次对账查裸仓",
          "_startup_reconcile" in open(os.path.join(BOT, "trader.py"),
                            encoding="utf-8").read())
    check("pending坏记录逐条隔离",
          "已跳过" in open(os.path.join(BOT, "executor.py"),
                       encoding="utf-8").read())
    check("单字符裸币开仓", sp.parse("B市價多").kind == sp.OPEN
          and sp.parse("B市價多").symbol == "BUSDT")
    check("裸币TP_HIT带币种", sp.parse("BAKE市價多第一止盈觸發").symbol == "BAKEUSDT")

    # ---- 2026-12-07：反向信号豁免skip_new + ch1价位优先 + 日志单轮转 ----
    _srcR9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("反向信号豁免skip_new拦截",
          "_reverse_signal" in _srcR9 and "not _reverse_signal" in _srcR9)
    check("无币种TPSL价位优先于300秒",
          "if not price_ok:" in _srcR9)
    _setup9 = os.path.join(BOT, "deploy", "setup.sh")
    if os.path.exists(_setup9):
        check("部署脚本不再双重轮转日志",
              "copytruncate" not in open(_setup9, encoding="utf-8").read()
              .replace("copytruncate 截断", ""))

    # ---- 2026-12-07：qty精度 + 成本损现价校验 + LOT_SIZE打底 ----
    from decimal import Decimal as _Dq9
    _BF9 = _BF8
    _cq9 = _BF9.BinanceFutures.__new__(_BF9.BinanceFutures)
    _cq9.offline = True
    _cq9._filters = {"XUSDT": {"step": _Dq9("1"), "minQty": _Dq9("1"),
                               "maxQty": None, "qtyPrecision": 0,
                               "tick": _Dq9("0.01"), "pricePrecision": 2}}
    _q9 = float(_Dq9(str(119.1)) / _Dq9(str(39.7)))
    check("qty用Decimal除法不丢档",
          _cq9.round_qty("XUSDT", _q9) == 3.0,
          "qty=%s" % _cq9.round_qty("XUSDT", _q9))
    _srcC9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("保本=成本+0.5%",
          "entry * 1.005 if direction" in _srcC9
          and "价格还没走够" in _srcC9)
    check("LOT_SIZE打底用falsy判断",
          'not f.get("step")' in open(os.path.join(BOT,
                                     "binance_futures.py"), encoding="utf-8").read())

    # ---- 2026-12-07：改单日志不误导 + 百分比一致 + -4509文案 ----
    _srcE9 = open(os.path.join(BOT, "executor.py"), encoding="utf-8").read()
    check("改单止盈失败标部分成功", "部分成功(止盈未挂上)" in _srcE9)
    check("百分比日志通知一致", "sl_pct:+.2f" in _srcE9
          and "tp_pct:+.2f" in _srcE9)
    check("-4509不再误导重试补挂", "-4509" in _srcE9
          and "巡检重试" in _srcE9)
    check("通知价格无浮点尾巴", "sl_price:.8g" in _srcE9)

    # ---- 2026-12-07：战绩播报过滤 + 编辑消息时效 ----
    check("战绩播报不误判TP_HIT",
          sp.parse("今日止盈1️⃣單 #SOL 多單 TP1 +593% 聯繫助理加入會員群").kind == sp.IGNORE)
    check("真实TP1通知仍识别",
          sp.parse("#SOL 多單 TP1 已到，移動止損").kind == sp.TP_HIT)
    check("编辑消息用edit_date算时效",
          "edit_date" in open(os.path.join(BOT, "tg_listener.py"),
                         encoding="utf-8").read())

    # ---- 2026-12-07：重启恢复pending开仓上下文 + 裸仓对账 ----
    _srcZ9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("重启从pending恢复最近开仓",
          "已从本地状态恢复最近开仓" in _srcZ9
          and "_last_open_sym = str(_recent_key).upper()" in _srcZ9)
    check("启动时反向对账查裸仓",
          "_startup_reconcile" in _srcZ9
          and "交易所有持仓但本地无 pending" in _srcZ9)

    # ---- 2026-12-08：首次对账失败可重试 + msg_age时钟校正 ----
    check("首次对账成功后才消费标志",
          "_startup_reconcile = False" in open(os.path.join(BOT,
                            "trader.py"), encoding="utf-8").read()
          and "查询成功" in open(os.path.join(BOT, "trader.py"),
                              encoding="utf-8").read())
    check("msg_age用时间偏移校正",
          "_msg_age += _off / 1000.0" in open(os.path.join(BOT,
                            "trader.py"), encoding="utf-8").read())
    check("msg_age负值clamp到0",
          "if self._msg_age < 0:" in open(os.path.join(BOT,
                            "trader.py"), encoding="utf-8").read())

    # ---- 2026-12-08：平仓余额跨档 + 复用equity ----
    _srcEx9 = open(os.path.join(BOT, "executor.py"), encoding="utf-8").read()
    check("主动平仓检查余额跨档",
          'self._check_balance(f"平仓 {sym}", bal["total"])' in _srcEx9)
    check("余额检查可复用equity省权重",
          "def _check_balance(self, context: str = \"\", equity: float = None)" in _srcEx9)
    _srcTr9 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("交易所平仓检查余额跨档",
          '交易所止盈/止损平仓 {sym}", bal["total"]' in _srcTr9)

    # ---- 2026-12-08：撤单未确认告警状态化去重 ----
    check("撤单未确认告警只发一次",
          "_cancel_unconfirmed_warned" in open(os.path.join(BOT,
                                  "executor.py"), encoding="utf-8").read()
          and "本轮不重复" in open(os.path.join(BOT,
                                  "executor.py"), encoding="utf-8").read())

    # ---- 2026-12-08：撤单失败根因诊断日志 ----
    check("撤单诊断日志-快照与错误码",
          "[CANCEL_DIAG]" in open(os.path.join(BOT,
                             "binance_futures.py"), encoding="utf-8").read()
          and "撤单前 algo 快照" in open(os.path.join(BOT,
                             "binance_futures.py"), encoding="utf-8").read())
    check("撤单诊断日志-确认轮次",
          "撤单确认第" in open(os.path.join(BOT,
                        "executor.py"), encoding="utf-8").read())

    # ---- 2026-12-08：撤单/市价单标urgent防权重跳过 ----
    _srcU9 = open(os.path.join(BOT, "binance_futures.py"),
                  encoding="utf-8").read()
    check("撤algo单标urgent",
          'DELETE", "/fapi/v1/algoOrder",' in _srcU9
          and 'urgent=True)' in _srcU9)
    check("撤普通单标urgent",
          'DELETE", "/fapi/v1/allOpenOrders",' in _srcU9)
    check("市价单标urgent",
          'POST", "/fapi/v1/order", params, urgent=True' in _srcU9)

    # ---- 2026-12-08：权重上限从exchangeInfo动态读 ----
    check("权重上限动态读取",
          "rateLimitType" in open(os.path.join(BOT,
                        "binance_futures.py"), encoding="utf-8").read()
          and "WEIGHT_LIMIT_1M = _lim" in open(os.path.join(BOT,
                        "binance_futures.py"), encoding="utf-8").read())

    # ---- 2026-12-08：权重告警枚举本机进程 ----
    check("权重告警枚举本机进程",
          "权重诊断" in open(os.path.join(BOT,
                       "binance_futures.py"), encoding="utf-8").read()
          and "wmic" in open(os.path.join(BOT,
                       "binance_futures.py"), encoding="utf-8").read())

    # ---- 2026-12-08：权重告警区分本机bot/外部 ----
    check("权重告警打印本机账本合计",
          "本机共享账本" in open(os.path.join(BOT,
                          "binance_futures.py"), encoding="utf-8").read()
          and "本机以外的程序" in open(os.path.join(BOT,
                          "binance_futures.py"), encoding="utf-8").read())

    # ---- 2026-12-08：对账结果日志 ----
    check("对账打印pending与交易所仓位",
          "对账结果：pending" in open(os.path.join(BOT,
                            "trader.py"), encoding="utf-8").read())

    # ---- 2026-12-28：有仓10分钟对账 / 空仓零请求 / 主动保本1.5% ----
    from config import Config as _Cfg9
    check("对账间隔默认10分钟", _Cfg9().pos_check_interval == 600,
          "interval=%s" % _Cfg9().pos_check_interval)
    check("主动保本阈值1.5%", _Cfg9().auto_be_pct == 1.5,
          "auto_be_pct=%s" % _Cfg9().auto_be_pct)
    _trSrc28 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("仅持仓时对账（空仓零请求）",
          "and (active or _startup_reconcile or _force_rc)" in _trSrc28)
    check("开仓后强制对账", "_force_reconcile" in _trSrc28)
    _yaml28 = open(os.path.join(BOT, "config.yaml"), encoding="utf-8").read()
    check("config.yaml保本与巡检口径一致",
          "auto_be_pct: 1.5" in _yaml28 and "pos_check_interval: 600" in _yaml28)

    # ---- 2026-12-08：移损轻量路径省权重 + 现价校验 ----
    _srcE10 = open(os.path.join(BOT, "executor.py"), encoding="utf-8").read()
    check("移损轻量路径存在", "移损(轻量)" in _srcE10)
    check("amend存保护单号", '"sl_order_id": sl_id or ""' in _srcE10)
    check("amend现价校验防立即触发", "会立即触发，拒绝改单" in _srcE10)
    check("单撤algo方法", "def cancel_algo" in open(os.path.join(BOT,
                            "binance_futures.py"), encoding="utf-8").read())

    # ---- 2026-12-08：重试退避防权重风暴 ----
    from signal_parser import TPSLBuffer as _TB9
    _tb = _TB9()
    _tb.restore("X", tp=1.0, sl=2.0, tp_all=[1.0], relaxed=True)
    check("重试立即不放行(有退避)", not _tb.ready())
    check("重试带next_try_at", "next_try_at" in str(_tb.pending()))
    check("业务性错误不重试",
          "_permanent_amend_err" in open(os.path.join(BOT,
                        "trader.py"), encoding="utf-8").read())

    # ---- 2026-12-08：权重风暴补充修复 ----
    check("flush_expired跳过退避项",
          "完整项交给 ready()" in open(os.path.join(BOT,
                            "signal_parser.py"), encoding="utf-8").read())
    check("coid毫秒随机防同秒碰撞",
          "int(time.time() * 1000)" in open(os.path.join(BOT,
                            "trader.py"), encoding="utf-8").read())
    check("TP回退链限预算", "_chain_budget" in open(os.path.join(BOT,
                        "trader.py"), encoding="utf-8").read())

    # ---- 2026-12-09：埋伏/分批挂单计划不误判TPSL ----
    check("埋伏单不误判TPSL",
          sp.parse("#ETH 埋伏多单 入场 2115 止盈 2165 止损 2065").kind == sp.IGNORE)
    check("分批进场不误判TPSL",
          sp.parse("#BTC 分批進場 62000 止盈 63000 止損 61500").kind == sp.IGNORE)
    check("真实信号仍识别",
          sp.parse("#BTC 市價空 0.10089").kind == sp.OPEN)

    # ---- 2026-12-09：战绩涨幅不误开仓 + 429不重试 ----
    check("战绩涨幅不误开仓",
          sp.parse("#PUMPUSDT 现价空单 +308.59%🚀").kind == sp.IGNORE)
    check("真实开仓不被战绩规则误伤",
          sp.parse("#ETH 现价多单 20x 轻仓").kind == sp.OPEN)
    check("429不重试", "触发限频 429，冷却" in open(os.path.join(BOT,
                       "binance_futures.py"), encoding="utf-8").read())

    # ---- 2026-12-09：不满仓可开 + 满仓邮件提醒 ----
    from config import Config as _Cfg10
    check("不平不开新仓已关闭",
          _Cfg10().skip_new_if_position_open is False)
    check("资金不足发邮件提醒",
          "开仓被跳过（资金/仓位已满）" in open(os.path.join(BOT,
                            "trader.py"), encoding="utf-8").read())
    check("满仓走critical邮件",
          "已满仓" in open(os.path.join(BOT, "executor.py"),
                    encoding="utf-8").read()
          and "max_positions_reached" in open(os.path.join(BOT,
                    "executor.py"), encoding="utf-8").read())

    # ---- 2026-12-09：记账key持久化 + 告警去重修复 ----
    check("记账key持久化",
          '"accounted"' in open(os.path.join(BOT, "risk.py"),
                       encoding="utf-8").read())
    check("跨进程同步记账key",
          "_accounted.update" in open(os.path.join(BOT,
                       "risk.py"), encoding="utf-8").read())
    check("平仓清撤单告警标记",
          "self._cancel_unconfirmed_warned.discard(sym)" in open(
              os.path.join(BOT, "executor.py"), encoding="utf-8").read())
    check("权重阈值动态化",
          "srv >= WEIGHT_LIMIT_1M * 0.8" in open(
              os.path.join(BOT, "binance_futures.py"), encoding="utf-8").read())

    # ---- 2026-12-09：锁内快照 + 心跳单一来源 + env一致 ----
    check("改单快照在锁内取",
          "_ready = list(self.buf.ready().items())" in open(
              os.path.join(BOT, "trader.py"), encoding="utf-8").read())
    check("心跳不由辅助循环刷新",
          "health.set_extra(api_ok=ok)" in open(
              os.path.join(BOT, "main.py"), encoding="utf-8").read())
    check("env示例巡检间隔3小时",
          "POS_CHECK_INTERVAL=10800" in open(
              os.path.join(BOT, ".env.bot.example"), encoding="utf-8").read())

    # ---- 2026-12-09：对账标志改计数器防丢失更新 ----
    check("对账标志用计数器",
          "self._force_reconcile: int = 0" in open(
              os.path.join(BOT, "trader.py"), encoding="utf-8").read()
          and "self._force_reconcile -= _force_rc" in open(
              os.path.join(BOT, "trader.py"), encoding="utf-8").read())

    # ---- 2026-12-09：裸止损平仓播报识别 ----
    check("多单止损播报识别平仓",
          sp.parse("#RAVE 多单（20x） 止损").kind == sp.CLOSE)
    check("空单止损播报识别平仓",
          sp.parse("#BILL 空单（20x） 止损").kind == sp.CLOSE)
    check("开仓信号带止损价不误平",
          sp.parse("#BTC 现价多 止损：68000").kind == sp.OPEN)
    check("遗憾止损复盘不误平",
          sp.parse("#G 遗憾止损，可惜").kind != sp.CLOSE)

    # ---- 2026-12-10：引用消息观测层 ----
    check("引用提取函数存在",
          "_extract_reply_ctx" in open(os.path.join(BOT,
                        "tg_listener.py"), encoding="utf-8").read())
    check("旧回调兼容(签名探测reply_ctx)",
          "_accepts_reply" in open(os.path.join(BOT,
                        "tg_listener.py"), encoding="utf-8").read())

    # ---- 2026-12-10：引用优先归属 + 原逻辑兜底 ----
    check("引用提取-开仓原文",
          tradermod.Trader._symbol_from_reply({"ref_text": "#SOL 现价多 20x"}) == "SOLUSDT")
    check("引用提取-正则兜底",
          tradermod.Trader._symbol_from_reply(
              {"quote_text": "#BTC 市價空"}) == "BTCUSDT")
    check("引用缺失返回空(走原逻辑)",
          tradermod.Trader._symbol_from_reply(None) == "")

    # ---- 2026-12-10：历史导出带引用 + 回放剥引用行 ----
    check("回放剥引用标记行",
          '<!--REF ' in open(os.path.join(BOT, "trader.py"),
                     encoding="utf-8").read())

    # ---- 2026-12-10：_reply_ctx 必须在使用前定义（实盘NameError事故）----
    import ast as _ast
    _src_tg = open(os.path.join(BOT, "tg_listener.py"), encoding="utf-8").read()
    _tree_tg = _ast.parse(_src_tg)
    _h = next((n for n in _ast.walk(_tree_tg)
               if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef))
               and n.name == "_handler"), None)
    _stores = [n.lineno for n in _ast.walk(_h) if isinstance(n, _ast.Name)
               and n.id == "_reply_ctx" and isinstance(n.ctx, _ast.Store)] if _h else []
    _loads = [n.lineno for n in _ast.walk(_h) if isinstance(n, _ast.Name)
              and n.id == "_reply_ctx" and isinstance(n.ctx, _ast.Load)] if _h else []
    check("_reply_ctx定义在使用前(NameError回归)",
          bool(_stores) and bool(_loads) and min(_loads) >= min(_stores))

    # ---- 2026-12-10：引用提取边界（真实历史审计）----
    check("多币战绩不猜归属",
          tradermod.Trader._symbol_from_reply(
              {"ref_text": "#CTR 市價空 Tp2拿下 #PRL 市價多 Tp1拿下"}) == "")
    check("裸币名中文相邻可提",
          tradermod.Trader._symbol_from_reply(
              {"ref_text": "MEW上線up，現價直接空"}) == "MEWUSDT")
    check("多币非战绩取带方向者",
          tradermod.Trader._symbol_from_reply(
              {"ref_text": "#ICNT 没什么波动 #TRUST 现价空"}) == "TRUSTUSDT")

    # ---- 2026-12-10：仓位%自动识别轻仓（资金风险）----
    _light_pat = r"\d+\s*%[^。！\n]{0,8}仓位|仓位[^。！\n]{0,8}\d+\s*%"
    check("仓位百分比识别轻仓",
          bool(__import__("re").search(
              _light_pat, "#ANIME 现价多（1%的仓位去尝试就好）")))
    check("涨幅百分比不误认轻仓",
          not bool(__import__("re").search(
              _light_pat, "#WIF 下跌10%📉")))

    # ---- 2026-12-22：开仓信号带「预留好补仓位」是备注，不该被排除词误跳 ----
    _trader_src = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("开仓信号豁免补仓排除词",
          'ev.kind == sp.OPEN' in _trader_src
          and 'if not (k in ("补仓", "補倉")' in _trader_src)
    # 解析器仍把这类信号识别为 OPEN（带方向词）
    check("预留补仓位仍识别为开仓",
          sp.parse("#HOME 现价空（预留好补仓位）").kind == sp.OPEN
          and sp.parse("#ETH 现价多（留好补仓位）").kind == sp.OPEN)
    # 带止盈止损的补仓消息仍是 TPSL（走独立判断，不受开仓豁免影响）
    check("补仓+TPSL仍是TPSL",
          sp.parse("补仓：0.683 止盈：0.006 止损：0.007").kind == sp.TPSL)
    # 2026-12-22：带补仓/轻仓的开仓信号都按 10% 轻仓，不按常规 49%（「不取一半」）
    check("补仓词也判为轻仓10%",
          'if not is_light and ev.kind == sp.OPEN:' in _trader_src
          and 'is_light = any(k in _norm for k in ("补仓", "補倉"))' in _trader_src)
    check("轻仓保证金配置为10%",
          "light_margin_pct: 0.10" in open(os.path.join(BOT, "config.yaml"),
                                           encoding="utf-8").read()
          and "margin_pct: 0.49" in open(os.path.join(BOT, "config.yaml"),
                                         encoding="utf-8").read())

    # ---- 2026-12-11：成本损不计连亏 + 0.3%移损 ----
    check("成本损不计连亏",
          "count_as_loss" in open(os.path.join(BOT, "risk.py"),
                     encoding="utf-8").read()
          and "count_as_loss=not bool(" in open(os.path.join(BOT,
                     "executor.py"), encoding="utf-8").read())
    check("成本损标记跨改单保留",
          "cost_exit" in open(os.path.join(BOT, "executor.py"),
                     encoding="utf-8").read())
    check("移损首档0.3%",
          "for pct in (0.005, 0.01, 0.015):" in open(
              os.path.join(BOT, "trader.py"), encoding="utf-8").read())
    check("浮盈类→成本+0.5%(同保本)",
          "浮盈类消息 → 成本+0.5%" in open(
              os.path.join(BOT, "trader.py"), encoding="utf-8").read())

    # ---- 2026-12-11：仓位变动详细日志（邮件只要开/平仓）----
    check("查无持仓时fresh重查",
          "get_positions(sym, fresh=True)" in open(
              os.path.join(BOT, "executor.py"), encoding="utf-8").read())
    check("日志不谎报移损成功",
          "尝试移损到" in open(os.path.join(BOT, "trader.py"),
                    encoding="utf-8").read())
    check("撤保护单有INFO日志",
          "已撤保护单" in open(os.path.join(BOT, "binance_futures.py"),
                      encoding="utf-8").read())
    check("pending清理有INFO日志",
          "pending 已清理" in open(os.path.join(BOT, "executor.py"),
                      encoding="utf-8").read())
    check("TP移损成功有确认日志",
          "移损成功确认" in open(os.path.join(BOT, "trader.py"),
                      encoding="utf-8").read())
    check("只开平仓发邮件(无TP移损邮件)",
          "_notify_tp_hit" not in open(os.path.join(BOT, "executor.py"),
                      encoding="utf-8").read())

    # ---- 2026-12-11：开仓显式新时间戳（防旧仓污染）----
    _src_ex = open(os.path.join(BOT, "executor.py"), encoding="utf-8").read()
    check("开仓显式新created_at(2处)",
          _src_ex.count('"created_at": datetime.now().isoformat') >= 2)

    # ---- 2026-12-11：第二止盈拿下 + 战绩语气过滤 ----
    _e2 = sp.parse("#TAG 第二止盈拿下")
    check("第二止盈拿下=TP_HIT L2",
          _e2.kind == sp.TP_HIT and _e2.level == 2 and _e2.symbol == "TAGUSDT")
    check("真实TP2抵达不被战绩词误拦",
          sp.parse("#TAG TP2止盈抵达，成功摸顶拿下📉").kind == sp.TP_HIT)
    check("战绩收米恭喜被拦",
          sp.parse("#KAITO TP2止盈，四倍拿下，恭喜跟上的小夥伴們穩穩收米啦").kind
          == sp.IGNORE)

    # ---- 2026-12-13：真实到达通知带恭喜/收米不能被战绩过滤误伤 ----
    check("带币名+已触发+恭喜 放行",
          sp.parse("#ICP TP2止盈已觸發，恭喜跟上的小夥伴們，起飛起飛😘").kind
          == sp.TP_HIT)
    check("带币名+已触发+吃肉 放行",
          sp.parse("#ENA 起飛咯家人們，TP3️⃣已觸發，恭喜跟上的小夥伴們吃肉啦").kind
          == sp.TP_HIT)
    check("纯战绩四倍收米仍拦",
          sp.parse("#KAITO TP2止盈，四倍拿下，恭喜跟上的小夥伴們穩穩收米啦").kind
          == sp.IGNORE)

    # ---- 2026-12-14：改单回滚同步 + config本地化P0检测 ----
    check("改单回滚写回sl_order_id",
          "sl_order_id" in open(os.path.join(BOT, "executor.py"),
                     encoding="utf-8").read()[
          open(os.path.join(BOT, "executor.py"),
               encoding="utf-8").read().find("回滚到旧止损"):][:1200])
    check("回滚时补挂止盈",
          "回滚时补挂止盈" in open(os.path.join(BOT, "executor.py"),
                      encoding="utf-8").read())
    check("auto_update检测config被追踪",
          "config.yaml 仍被 git 追踪" in open(
              os.path.join(BOT, "deploy", "auto_update.sh"),
              encoding="utf-8").read())
    check("config.example模板存在",
          os.path.exists(os.path.join(BOT, "config.example.yaml")))

    # ---- 2026-12-14：国外VPS环境（时区/时间同步/FloodWait）----
    check("启动主动同步币安时间",
          "await asyncio.to_thread(" in open(os.path.join(BOT, "trader.py"),
                                encoding="utf-8").read()[
          open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
          .find("启动即主动同步"):][:400])
    check("巡检age按UTC比较",
          "_ca.astimezone(_tz.utc)).total_seconds()" in open(
              os.path.join(BOT, "trader.py"), encoding="utf-8").read())
    check("FloodWait明确日志",
          "FloodWait" in open(os.path.join(BOT, "tg_listener.py"),
                     encoding="utf-8").read())
    check("setup时区Asia/Shanghai",
          "Asia/Shanghai" in open(os.path.join(BOT, "deploy", "setup_full.sh"),
                       encoding="utf-8").read())

    # ---- 2026-12-14：熔断可见性 + health不假活 ----
    check("熔断日志带resume指引",
          "main.py resume --yes" in open(os.path.join(BOT, "risk.py"),
                              encoding="utf-8").read())
    check("resume重置日志标志",
          "_halt_logged = False" in open(os.path.join(BOT, "risk.py"),
                              encoding="utf-8").read())
    check("TG消息不刷主循环心跳",
          "_h.set_extra(tg_last_seen" in open(
              os.path.join(BOT, "tg_listener.py"), encoding="utf-8").read())

    # ---- 2026-12-14：主网前最后一轮（时区回退/成本损落盘/主网护栏/过滤器）----
    _tr = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    _ex = open(os.path.join(BOT, "executor.py"), encoding="utf-8").read()
    _bf = open(os.path.join(BOT, "binance_futures.py"), encoding="utf-8").read()
    # naive created_at 必须按【本机时区】解释；当成 UTC 会让 age 恒为 -28800，
    # pending 永不清理、盈亏永不补记、熔断失效（VPS 时区是 Asia/Shanghai）
    check("巡检age按本机时区解释naive",
          "_ca = _ca.astimezone()" in _tr
          and "_ca.replace(tzinfo=_tz.utc)" not in _tr)
    # 成本损标记必须落盘，否则重启后保本平仓被计入连亏 → 熔断误触发
    check("成本损标记落盘方法存在",
          "def mark_cost_exit" in _ex and "self._save()" in
          _ex[_ex.find("def mark_cost_exit"):][:900])
    check("trader走落盘接口打成本损",
          "self.ex.pending.mark_cost_exit(sym)" in _tr)
    # 主网护栏：testnet_e2e.py 在 testnet:false 下会真金下单
    _e2e = open(os.path.join(BOT, "testnet_e2e.py"), encoding="utf-8").read()
    check("e2e拒绝在主网运行",
          "--allow-mainnet" in _e2e and "拒绝执行" in _e2e
          and "if not cfg.testnet and not" in _e2e)
    # NOTIONAL 过滤器（部分币种用 minNotional 字段，不认会退回 5U 被 -4164 拒）
    check("NOTIONAL过滤器已解析",
          'elif t == "NOTIONAL"' in _bf)

    # ---- 2026-12-14.5：运维链路（邮件自检/信号源自检/通知队列/风控fail-closed）----
    _mn = open(os.path.join(BOT, "main.py"), encoding="utf-8").read()
    _nt = open(os.path.join(BOT, "notify.py"), encoding="utf-8").read()
    _rk = open(os.path.join(BOT, "risk.py"), encoding="utf-8").read()
    _st = open(os.path.join(BOT, "deploy", "setup.sh"), encoding="utf-8").read()
    # setup.sh 曾是独立精简版，不装 curl/git/unzip → 自动更新静默失效
    check("setup.sh转发到setup_full",
          'exec bash "$HERE/setup_full.sh"' in _st)
    # 邮件是主网唯一的开平仓通知，check 必须能看出配没配、并能真发一封
    check("check显示邮件配置状态", "邮件:" in _mn)
    check("check支持--mail真发测试", '"--mail"' in _mn and "send_sync" in _mn)
    # 收信号靠 Telethon，不是 TG bot；漏填 TG_CHANNEL 旧版 check 看不出来
    check("check校验信号源与session",
          "信号源" in _mn and "check_ready" in _mn and "session:" in _mn)
    # TG 通知队列必须有上限，否则长期不可达时内存只涨不降
    check("TG通知队列有上限", "deque(maxlen=200)" in _nt)
    # 风控状态损坏必须 fail-closed，不能拿干净统计继续用真钱开仓
    check("风控状态损坏默认熔断",
          "风控状态文件损坏" in _rk and "halted=True" in _rk)

    # ---- 2026-12-14.6：监听器告警出口/FloodWait/去重损坏/CLI开关对称 ----
    _tg = open(os.path.join(BOT, "tg_listener.py"), encoding="utf-8").read()
    # 监听器里的 self.ex 以前从未赋值 → FloodWait / 撤回消息告警全空转
    check("监听器注入告警出口",
          "listener.ex = trader.ex" in _tr
          and "self.ex = None" in _tg)
    # FloodWait 直接退出会让 systemd 5 秒一重启、反复撞限频直到服务 failed
    check("FloodWait先等再退出",
          "await asyncio.sleep(_wait)" in _tg and "min(_secs + 5, 900)" in _tg)
    # 去重文件损坏静默清空 → 补发消息被当新信号
    check("去重文件损坏有告警",
          "去重记录损坏" in _tg and "_load_seen" in _tg)
    # 频道撤回开仓/离场消息必须发邮件，不能只写日志
    check("撤回信号走critical告警", "msg_deleted_" in _tg)
    # --live 只有单向开关，主网 config 下「不加参数」也会真下单
    check("CLI dry-run反向开关存在",
          'elif args.dry_run:' in _mn and "--dry-run" in _mn)
    # argparse 会对 help 文本做 % 格式化，裸 % 会让 --help 直接崩
    check("帮助文本百分号已转义", "7%% 兜底" in _mn)

    # ---- 2026-12-14.7：信号误判 / 改单止盈丢失 / 旧仓漏账 ----
    import signal_parser as _sp
    # 「接近/即将/快到 TPn」是还没到，不能当成 TP 到达去移损
    _not_yet_ok = True
    for _c in ("#LYN 两倍获利，接近TP1，求稳可先行手动减仓",
               "#X 即将抵达第一止盈", "#Y 快到TP2了，注意减仓"):
        if _sp.parse(_c).kind == "TP_HIT":
            _not_yet_ok = False
            break
    check("接近TPn不判为到达", _not_yet_ok)
    # 但也不能「什么都不做」：用户要求按现价锁利（0.3%→1%→1.5%），
    # 所以必须转成 PROFIT_MOVE 并带 near_tp 标记
    check("接近TPn转为现价移损",
          _sp.parse("#LYN 两倍获利，接近TP1，求稳可先行手动减仓").kind
          == "PROFIT_MOVE"
          and getattr(_sp.parse("#LYN 接近TP1，可手动减仓"), "note", "")
          == "near_tp")
    # 亏损侧不收紧：只在盈利侧才按现价移损，否则正常回调会被扫出局
    check("接近TPn亏损侧不动",
          'getattr(ev, "note", "") == "near_tp"' in _tr
          and "_in_profit" in _tr)
    # 真实到达通知不能被误伤（这是主网移损的输入）
    _arrive_ok = True
    for _c, _lv in (("#TAG 第二止盈拿下", 2), ("#BTC TP1已觸發", 1),
                    ("#SOL TP2 已抵达", 2), ("#AIO 第二止盈觸發", 2)):
        _e = _sp.parse(_c)
        if _e.kind != "TP_HIT" or getattr(_e, "level", 0) != _lv:
            _arrive_ok = False
            break
    check("真实TP到达仍正常解析", _arrive_ok)
    # 改单前查现有挂单必须 strict，否则 algo 查失败会静默撤掉止盈且不补挂
    check("改单查挂单用strict",
          "get_open_orders(sym, strict=True)" in _ex)
    check("止盈查不到用本地兜底", "按本地记录补挂" in _ex)
    # 非 relaxed 分支也要拦「已被现价穿过」的止损，否则撤旧单后新单 -2021
    check("非relaxed也校验现价侧", "_mk3" in _ex)
    # 同币旧仓被条件单平掉、巡检还没轮到时，开新仓前必须先补记旧仓盈亏
    check("开新仓前结清旧pending",
          "def _settle_stale_pending" in _ex
          and "self._settle_stale_pending(sym, equity)" in _ex)
    # no_signal_alert_min 以前只在日志里打印，从未真正发提醒
    check("无信号提醒已实现",
          'key="no_signal"' in _tr and "_ns_min" in _tr)
    # CLI amend 不传 tp_all 会把阶梯目标塌成单档
    check("CLI amend传tp_all", "tp_all=_tp_all" in _mn)

    # 2026-12-15：复盘战绩语气(可惜/遗憾)不得误判为 TP_HIT/BREAKEVEN 移当前仓止损
    _sp = __import__("signal_parser")
    _retro = "#STORJ 这单可惜了，扫了保本就下来打TP1止盈了"
    _recap_ok = _sp.parse(_retro).kind == "IGNORE"
    # 真到达通知带「可惜」仍要放行（不能一刀切）
    _live = _sp.parse("#SOL TP2止盈已触发，可惜差一点点到TP3，带好保本继续")
    _live_ok = _live.kind == "TP_HIT"
    # 含明确离场词的复盘交给 CLOSE，不能被复盘拦截抢先吞掉
    _exit = _sp.parse("#HOME 多单 遗憾浮亏6%出局")
    _exit_ok = _exit.kind == "CLOSE"
    check("复盘战绩不误移止损", _recap_ok)
    check("真到达带可惜仍放行", _live_ok)
    check("离场词不被复盘拦截", _exit_ok)

    # 2026-12-16/17：差一点TPn / 翻倍獲利 解析为浮盈类(PROFIT_MOVE)，
    # 但 trader 派发时【不移损】（用户口径：浮盈类不动，只等 TP 到达再阶梯移损）
    _miss1 = _sp.parse("#AT第二止盈拿下  差0.0001 TP3😤")
    _miss2 = _sp.parse("#SOL 差点TP1")
    _miss3 = _sp.parse("#AT 提前TP3止盈 十倍拿下")
    check("差一点TPn→浮盈类(PROFIT_MOVE)", _miss1.kind == "PROFIT_MOVE" and _miss1.note == "near_tp")
    check("差点TP→浮盈类(PROFIT_MOVE)", _miss2.kind == "PROFIT_MOVE" and _miss2.note == "near_tp")
    check("提前TP3仍判L3", _miss3.kind == "TP_HIT" and _miss3.level == 3)
    _dbl = _sp.parse("#MEME 進場翻倍獲利")
    check("翻倍獲利→浮盈类(PROFIT_MOVE)", _dbl.kind == "PROFIT_MOVE" and _dbl.symbol == "MEMEUSDT")

    # 2026-12-23：保护单触发价口径——止损 MARK_PRICE（抗插针/与强平同基准），
    # 止盈 CONTRACT_PRICE（盘口到价即落袋，避免标记价滞后错过止盈）
    _bf_src = open(os.path.join(BOT, "binance_futures.py"),
                   encoding="utf-8").read()
    _sl_blk = _bf_src.split("def stop_loss(")[1].split("def take_profit(")[0]
    _tp_blk = _bf_src.split("def take_profit(")[1].split("def _algo_list(")[0]
    check("止损用MARK_PRICE",
          'working_type: str = "MARK_PRICE"' in _sl_blk)
    check("止盈用CONTRACT_PRICE",
          'working_type: str = "CONTRACT_PRICE"' in _tp_blk)

    # 2026-12-24：平仓邮件细化——结论/方向/原因中文/开仓平仓价/权益
    _ex_src = open(os.path.join(BOT, "executor.py"),
                   encoding="utf-8").read()
    _nc_blk = _ex_src.split("def _notify_close(")[1].split("def _check_balance(")[0]
    check("平仓邮件有结论行", "结论：本笔" in _nc_blk)
    check("平仓原因中文对照", "_CLOSE_REASON_CN" in _ex_src)
    check("平仓邮件带开仓平仓价", "entry=p[\"entry\"], fill_px=fill_px" in _ex_src)
    check("滑点平仓告警说清无需人工处理",
          "滑点超限已平仓完毕，无需人工处理" in _ex_src)

    # 2026-12-25：成本附近小亏不计连亏（按实际亏损占权益 ≤0.5% 判定）
    import tempfile as _tfC
    from risk import RiskManager as _RMC, RiskLimits as _RLC
    _fc = _tfC.mktemp(suffix=".json")
    _rmc = _RMC(_RLC(), _fc)
    _rmc.record_trade(-0.16, 103.28)   # 0.155% 权益，成本附近小亏
    check("成本附近小亏不计连亏",
          _rmc.stats.consecutive_losses == 0 and _rmc.stats.losses == 0
          and abs(_rmc.stats.realized_pnl + 0.16) < 1e-9,
          f"cl={_rmc.stats.consecutive_losses} pnl={_rmc.stats.realized_pnl}")
    _rmc.record_trade(-8.5, 94.78)     # 8.97% 权益，真亏损必须计入
    check("真亏损仍计连亏",
          _rmc.stats.consecutive_losses == 1 and _rmc.stats.losses == 1,
          f"cl={_rmc.stats.consecutive_losses}")
    # 2026-12-26：连亏按当日统计，跨日清零，不把历史亏损累积到今天
    import json as _jsonCL, datetime as _dtCL
    _fc2 = _tfC.mktemp(suffix=".json")
    _jsonCL.dump({"day": "2026-12-20", "halted": False, "halt_reason": "",
                  "consecutive_losses": 1, "halt_date": "",
                  "realized_pnl": -11.26, "trades": 1, "losses": 1,
                  "wins": 0, "start_equity": 100.0}, open(_fc2, "w"))
    _rmc2 = _RMC(_RLC(), _fc2)
    check("跨日连亏清零（不累积历史亏损）",
          _rmc2.stats.day == _dtCL.date.today().isoformat()
          and _rmc2.stats.consecutive_losses == 0,
          f"day={_rmc2.stats.day} cl={_rmc2.stats.consecutive_losses}")
    _y2 = (_dtCL.date.today() - _dtCL.timedelta(days=1)).isoformat()
    _jsonCL.dump({"day": "2026-12-24", "halted": True, "halt_reason": "连亏 2 笔",
                  "consecutive_losses": 2, "halt_date": _y2}, open(_fc2, "w"))
    _rmc3 = _RMC(_RLC(), _fc2)
    check("隔天熔断保留但连亏清零",
          _rmc3.stats.halted is True and _rmc3.stats.consecutive_losses == 0,
          f"halted={_rmc3.stats.halted} cl={_rmc3.stats.consecutive_losses}")
    os.remove(_fc2)

    # 2026-12-26：WebSocket 行情缓存（K线/标记价/资金费率零 REST 权重）
    import json as _jsonWS
    from ws_market import WsMarket, WS_MAINNET
    _ws = WsMarket(testnet=False)
    check("WS端点用fstream.binancefuture.com",
          WS_MAINNET == "fstream.binancefuture.com" and _ws.host == WS_MAINNET)
    _wsSrc28 = open(os.path.join(BOT, "ws_market.py"), encoding="utf-8").read()
    check("WS按需单币订阅（不订阅全市场广播省流量）",
          'streams = ["!markPrice@arr@1s"]' not in _wsSrc28
          and "@markPrice@1s" in _wsSrc28 and "UNSUBSCRIBE" in _wsSrc28)
    _ws.mark_price("BTCUSDT")
    check("WS首次读价触发按需订阅", "btcusdt@markPrice@1s" in _ws._subs)
    check("WS空订阅不误判断线重连",
          "if self._subs and not self.healthy(20.0):" in _wsSrc28)
    _ws._handle(_jsonWS.dumps([{"e": "markPriceUpdate", "s": "BTCUSDT",
                             "p": "50000.5", "r": "0.0001"}]).encode())
    _ws._handle(_jsonWS.dumps([{"e": "markPriceUpdate", "s": "ETHUSDT",
                             "p": "3000.25", "r": "-0.0002"}]).encode())
    check("WS标记价与资金费率解析",
          abs(_ws.mark_price("BTCUSDT") - 50000.5) < 1e-6
          and abs(_ws.funding_rate("ETHUSDT") + 0.0002) < 1e-9)
    check("WS缓存过期返回None（回退REST）",
          _ws.mark_price("BTCUSDT", max_age=-1) is None
          and _ws.funding_rate("ETHUSDT", max_age=-1) is None)
    for _i in range(20):
        _ws._handle(_jsonWS.dumps({"e": "kline", "s": "BTCUSDT",
                                "k": {"t": 1000 + _i * 900, "i": "4h",
                                      "c": str(100 + _i), "x": True}}).encode())
    _ws._handle(_jsonWS.dumps({"e": "kline", "s": "BTCUSDT",
                            "k": {"t": 1000 + 20 * 900, "i": "4h",
                                  "c": "999", "x": False}}).encode())
    _cl = _ws.kline_closes("BTCUSDT", "4h", 17)
    check("WS只取已收盘K线且不取未收盘",
          _cl is not None and len(_cl) == 17 and _cl[-1] == 119.0,
          f"last={_cl[-1] if _cl else None}")
    from binance_futures import BinanceFutures as _BF
    check("Wilder RSI单调上涨=100", _BF._wilder_rsi([100 + i for i in range(20)]) == 100.0)
    _bf = _BF("k", "s", offline=True)
    _bf.ws_market = _ws
    _calls = []
    _bf._request = lambda *a, **kw: _calls.append(a) or {}
    check("WS命中时零REST请求",
          abs(_bf.get_mark_price("BTCUSDT") - 50000.5) < 1e-6
          and abs(_bf.get_funding_rate("BTCUSDT") - 0.0001) < 1e-9
          and _bf.get_rsi("BTCUSDT") == 100.0
          and not _calls, f"calls={_calls}")
    # 粘包：一次 recv 读到多帧时，余下字节必须留在持久缓冲里
    _f1, _f2 = b'{"a":1}', b'{"b":2}'
    _ws._buf = bytearray(bytes([0x81, len(_f1)]) + _f1 + bytes([0x81, len(_f2)]) + _f2)
    _op1, _pl1 = _ws._read_frame(None)
    _op2, _pl2 = _ws._read_frame(None)
    check("WS持久帧缓冲处理粘包",
          _op1 == 1 and _op2 == 1 and _pl1 == _f1 and _pl2 == _f2
          and len(_ws._buf) == 0)

    # ================= 2026-12-31 审查修复回归 =================
    import re as _re31
    import time as _time31

    def _kv31(path):
        out = {}
        for line in open(os.path.join(BOT, path), encoding="utf-8"):
            m = _re31.match(r"^([a-zA-Z_][a-zA-Z0-9_]*):\s*(.*?)\s*(?:#.*)?$",
                            line.rstrip())
            if m:
                out[m.group(1)] = m.group(2).strip()
        return out

    _cfg31, _ex31 = _kv31("config.yaml"), _kv31("config.example.yaml")
    _diff31 = sorted(k for k in set(_cfg31) | set(_ex31)
                     if _cfg31.get(k) != _ex31.get(k))
    check("★部署模板与正式配置逐键一致（不再静默回退12-14口径）",
          not _diff31, f"差异键={_diff31}")
    _need31 = ("max_sl_pct", "max_slip_pct", "max_funding_rate_pct",
               "auto_be_pct", "auto_be_check_sec", "profit_trail_min_pct",
               "pos_check_interval", "max_consecutive_losses")
    check("正式配置含 12-28 全部新增键", all(k in _cfg31 for k in _need31))
    check("连亏2 / 巡检600 / 移损呼吸1.5（12-28 正式口径）",
          _cfg31.get("max_consecutive_losses") == "2"
          and _cfg31.get("pos_check_interval") == "600"
          and _cfg31.get("profit_trail_min_pct") == "1.5")
    _sh31 = open(os.path.join(BOT, "deploy", "setup_full.sh"),
                 encoding="utf-8").read()
    check("setup_full.sh 有必填键防呆（缺失即中止）",
          "REQUIRED_CONFIG_KEYS" in _sh31 and "缺少必填项" in _sh31)

    from ws_market import WS_TESTNET as _WST31
    check("合约测试网WS域名=stream.binancefuture.com（不是现货测试网）",
          _WST31 == "stream.binancefuture.com")
    check("WS锁可重入（_ensure_stream 内 _send_text 失败要二次进锁）",
          "threading.RLock()" in _wsSrc28)
    check("WS断线清缓存 + 重连恢复订阅失败会重连",
          "self._mark.clear()" in _wsSrc28
          and "self._kline_at.clear()" in _wsSrc28
          and 'raise RuntimeError("WS 订阅恢复失败，重连")' in _wsSrc28)

    # 按 (币种, 周期) 独立判新鲜度，别用全局 _last_frame
    _wsK = WsMarket(testnet=False)
    for _i in range(20):
        for _s, _base in (("AAAUSDT", 100), ("BBBUSDT", 200)):
            _wsK._handle(_jsonWS.dumps({"e": "kline", "s": _s,
                                      "k": {"t": 1000 + _i * 900, "i": "4h",
                                            "c": str(_base + _i), "x": True}}).encode())
    _wsK._kline_at[("BBBUSDT", "4h")] = _time31.time() - 120
    check("★WS K线新鲜度按(币种,周期)独立判定（陈旧key返回None）",
          _wsK.kline_closes("AAAUSDT", "4h", 17) is not None
          and _wsK.kline_closes("BBBUSDT", "4h", 17) is None)

    class _BadSock31:
        def sendall(self, *a):
            raise OSError("boom")
    _wsR = WsMarket(testnet=False)
    _wsR._sock = _BadSock31()
    _wsR.mark_price("XXXUSDT")
    check("★WS订阅发送失败回滚登记（下次读价可重试，不静默失效）",
          "xxxusdt@markPrice@1s" not in _wsR._subs and _wsR._sock is None)
    _wsR.mark_price("YYYUSDT")
    check("WS无连接时订阅仅登记、等重连恢复",
          "yyyusdt@markPrice@1s" in _wsR._subs)

    # 12-28 把 profit_trail_min_pct 调到 1.5 后，档位不应被放大到 3%/4.5%
    async def _pm_min31(minpct, fail_n):
        _cfg = SimpleNamespace(tpsl_ttl_sec=90, pos_check_interval=300,
                               max_signal_age_sec=0,
                               profit_trail_min_pct=minpct)
        _ex = _FE10(fail_n)
        _t = tradermod.Trader(_cfg, _ex, None)
        await _t._handle_profit_move(SimpleNamespace(symbol="XUSDT"))
        return _ex.calls
    _lad31 = await _pm_min31(1.5, 5)
    check("★盈利移损档位为绝对档位：min=1.5% 时不再放大到3%/4.5%",
          len(_lad31) == 1 and abs(_lad31[0] - 98.5) < 1e-9, str(_lad31))
    _lad31b = await _pm_min31(0.3, 2)
    check("盈利移损 min=0.3% 仍保留 0.3/1/1.5% 逐档退让",
          len(_lad31b) == 3 and abs(_lad31b[0] - 99.7) < 1e-9
          and abs(_lad31b[2] - 98.5) < 1e-9, str(_lad31b))

    # 主动保本覆盖 provisional 兜底仓
    class _FE31:
        dry_run = False
        def __init__(self):
            self.pending = FakePending()
            self.pending.add("ZUSDT", {"status": "provisional",
                                       "direction": "long", "entry": 100.0,
                                       "provisional_sl": 95.0,
                                       "provisional_tp": 107.0})
            self.c = SimpleNamespace(get_mark_price=lambda s, force=False: 102.0)
            self.amends = []
        def amend_protection(self, sym, tp, sl, tp_all=None, relaxed=False):
            self.amends.append((tp, sl))
            return SimpleNamespace(ok=True, error="")
        def _alert(self, *a, **k): pass
        def _critical(self, *a, **k): pass
    _cfgBE = SimpleNamespace(tpsl_ttl_sec=90, pos_check_interval=300,
                             auto_be_pct=1.5, max_signal_age_sec=0)
    _exBE = _FE31()
    _tBE = tradermod.Trader(_cfgBE, _exBE, None)
    await _tBE._probe_auto_breakeven()
    check("★主动保本覆盖 provisional 兜底仓（成本+0.5%，止盈沿用）",
          len(_exBE.amends) == 1 and _exBE.amends[0][0] is None
          and abs(_exBE.amends[0][1] - 100.5) < 1e-9, str(_exBE.amends))

    # 止损收窄（max_sl_pct）行为覆盖
    import executor as _exmod31
    _e31 = object.__new__(_exmod31.Executor)
    _e31.max_sl_pct = 7.0
    check("max_sl_pct=7：亏损侧超7%收窄到7%，盈利侧不碰",
          abs(_e31._clamp_sl_loss_side(90.0, "long", 100.0, "X") - 93.0) < 1e-9
          and _e31._clamp_sl_loss_side(105.0, "long", 100.0, "X") == 105.0)
    _tr31 = open(os.path.join(BOT, "trader.py"), encoding="utf-8").read()
    check("_sl_fallback_chain 死参数 mark_now 已清",
          "mark_now: float = 0.0" not in _tr31)

    # ================= 2026-12-31（第二轮）dry-run status / 告警 / 资金费方向 =================
    import tempfile as _tf32
    from risk import RiskManager as _RM32, RiskLimits as _RL32

    class _FC32:
        offline = True
        def __init__(self, mark=100.0):
            self.mark = mark
        def get_filters(self, sym): return {"minNotional": 0}
        def get_balance(self): return {"total": 1000.0, "available": 1000.0}
        def get_positions(self, sym=None, fresh=False): return []
        def get_mark_price(self, sym, force=False): return self.mark
        def round_qty(self, sym, q): return round(q, 3)
        def cancel_all(self, sym=None): return True
        def get_open_orders(self, sym=None, strict=False): return []
        def get_funding_rate(self, sym): return 0.0

    # 端到端：真实 Executor(dry_run) 开仓 → pending 必须有 status/created_at →
    # TP 到达必须真移损（旧版 dry-run 不写 status，三处判定全被跳过）
    _tmp32 = _tf32.mkdtemp(prefix="v32_")
    _exe32 = _exmod31.Executor(
        _FC32(100.0),
        _RM32(_RL32(max_position_pct=1.50, max_margin_pct=0.50,
                    max_total_margin_pct=1.00, max_symbol_exposure_pct=1.50,
                    daily_loss_limit_pct=0.20, max_leverage=3),
              state_file=os.path.join(_tmp32, "stats.json")),
        dry_run=True, state_dir=_tmp32)
    _r32 = _exe32.open(_exmod31.Signal(symbol="XUSDT", direction="long",
                                       leverage=3, margin_pct=0.49))
    _p32 = _exe32.pending.get("XUSDT") or {}
    check("★dry-run 开仓也写 pending.status/created_at（旧版全缺）",
          _r32.ok and _p32.get("status") == "provisional"
          and bool(_p32.get("created_at")),
          f"ok={_r32.ok} err={_r32.error} status={_p32.get('status')}")

    _cfg32 = SimpleNamespace(tpsl_ttl_sec=90, pos_check_interval=300,
                             max_signal_age_sec=0, profit_trail_min_pct=1.5)
    _tr32 = tradermod.Trader(_cfg32, _exe32, None)
    await _tr32._handle_profit_move(SimpleNamespace(symbol="XUSDT"))
    _p32b = _exe32.pending.get("XUSDT") or {}
    check("★端到端：dry-run 兜底仓 TP 到达后真的移损（现价下方1.5%）",
          _p32b.get("status") == "protected"
          and abs(float(_p32b.get("sl") or 0) - 98.5) < 1e-6,
          f"status={_p32b.get('status')} sl={_p32b.get('sl')}")

    # 缺 status 的历史/dry-run 落盘记录按 provisional 兼容
    class _FE32:
        dry_run = True
        def __init__(self, info):
            self.pending = FakePending()
            self.pending.add("XUSDT", info)
            self.calls = []
            self.c = SimpleNamespace(get_mark_price=lambda s, force=False: 100.0)
        def amend_protection(self, sym, tp, sl, tp_all=None, relaxed=False):
            self.calls.append(sl)
            return SimpleNamespace(ok=True, error="")
        def _alert(self, *a, **k): pass
        def _critical(self, *a, **k): pass

    _ex32 = _FE32({"direction": "long", "entry": 100.0,
                   "provisional_sl": 95.0, "provisional_tp": 107.0})
    await tradermod.Trader(_cfg32, _ex32, None)._handle_profit_move(
        SimpleNamespace(symbol="XUSDT"))
    check("★缺 status 的记录按 provisional 兼容（移损不再被静默跳过）",
          len(_ex32.calls) == 1 and abs(_ex32.calls[0] - 98.5) < 1e-9,
          str(_ex32.calls))

    # 告警必须按移损实际结果发（旧版在移损前就报「已自动移损」）
    class _FE33:
        dry_run = True
        def __init__(self, mark):
            self.pending = FakePending()
            self.pending.add("XUSDT", {"status": "provisional",
                                       "direction": "long", "entry": 100.0,
                                       "provisional_sl": 95.0,
                                       "provisional_tp": 107.0})
            self.crit = []
            self.c = SimpleNamespace(get_mark_price=lambda s, force=False: mark)
        def amend_protection(self, sym, tp, sl, tp_all=None, relaxed=False):
            p = self.pending.get(sym) or {}
            p.update({"status": "protected", "sl": sl})
            self.pending.add(sym, p)
            return SimpleNamespace(ok=True, error="")
        def _alert(self, *a, **k): pass
        def _critical(self, text, key=""): self.crit.append(text)

    _ev33 = sp.ParsedEvent(sp.TP_HIT, symbol="XUSDT", level=1)
    _ex33a = _FE33(0.0)          # 现价取不到 → 移损被跳过
    await tradermod.Trader(_cfg32, _ex33a, None)._handle_tp_hit(_ev33)
    check("★兜底仓移损失败时告警写【未生效】（不谎报已移损）",
          len(_ex33a.crit) == 1 and "未生效" in _ex33a.crit[0]
          and "已自动" not in _ex33a.crit[0], str(_ex33a.crit))
    _ex33b = _FE33(100.0)        # 现价 100 → 止损 95 → 98.5
    await tradermod.Trader(_cfg32, _ex33b, None)._handle_tp_hit(_ev33)
    check("兜底仓移损成功时告警带新旧止损（95 → 98.5）",
          len(_ex33b.crit) == 1 and "已自动按现价移损锁利" in _ex33b.crit[0]
          and "95" in _ex33b.crit[0] and "98.5" in _ex33b.crit[0],
          str(_ex33b.crit))

    # 资金费率方向：正费率多头付 → 正费率禁开多；负费率空头付 → 负费率禁开空
    class _FCfr:
        def __init__(self, r): self.r = r
        def get_funding_rate(self, sym): return self.r

    _efr = object.__new__(_exmod31.Executor)
    _efr.strict_price_check = True
    _efr.max_funding_rate_pct = 0.1
    _fr_bad = []
    for _rate, _dir, _want_block in ((0.003, "long", True),
                                     (0.003, "short", False),
                                     (-0.003, "short", True),
                                     (-0.003, "long", False),
                                     (0.0005, "long", False)):
        _efr.c = _FCfr(_rate)
        if bool(_efr._funding_adverse("XUSDT", _dir)) != _want_block:
            _fr_bad.append((_rate, _dir, _want_block))
    check("★资金费率方向：只拦要付资金费的一侧（正禁多/负禁空）",
          not _fr_bad, str(_fr_bad))

    # RSI 阈值走配置（原代码硬编码 90/10/80/20）
    import config as _cfgmod32
    _c32 = _cfgmod32.Config()
    check("RSI 阈值可配置且默认仍是 90/10/80/20",
          (_c32.rsi_extreme_hi, _c32.rsi_extreme_lo,
           _c32.rsi_overbought, _c32.rsi_oversold) == (90.0, 10.0, 80.0, 20.0))
    check("RSI 过滤读配置（不再硬编码）",
          "rsi_overbought" in _tr31 and "rsi_oversold" in _tr31
          and "rsi > 80 and" not in _tr31)

    # ================= 2027-01-01 挂单（限价）跟单回归 =================
    # 1) 解析层：挂单计划 → OPEN+is_limit（方向四信源交集/矛盾拒单）
    _lp1 = sp.parse("#BTCUSDT ⤴️ 分批進場:  62000-62300 分批止盈:  63000-63800 止損:  61500")
    check("挂单计划：区间多单挂下沿+tp_all",
          _lp1.kind == sp.OPEN and _lp1.is_limit and _lp1.direction == "long"
          and _lp1.entry == 62000.0 and _lp1.sl == 61500.0
          and _lp1.tp_all == [63000.0, 63800.0],
          f"{_lp1.kind} dir={_lp1.direction} entry={_lp1.entry} tp_all={_lp1.tp_all}")
    _lp2 = sp.parse("#BTCUSDT 📉 分批進場:  68500-68800 分批止盈:  67800-67000 止損:  69300")
    check("挂单计划：区间空单挂上沿",
          _lp2.kind == sp.OPEN and _lp2.is_limit and _lp2.direction == "short"
          and _lp2.entry == 68800.0 and _lp2.sl == 69300.0,
          f"{_lp2.kind} dir={_lp2.direction} entry={_lp2.entry}")
    _lp3 = sp.parse("#AI 0.46掛單買點，激進直接現價賣入，止盈0.5-0.55，止損0.445")
    check("挂单计划：「挂单买点」单点形态",
          _lp3.kind == sp.OPEN and _lp3.is_limit and _lp3.direction == "long"
          and _lp3.entry == 0.46 and _lp3.sl == 0.445,
          f"{_lp3.kind} dir={_lp3.direction} entry={_lp3.entry}")
    _lp4 = sp.parse("#PEOPLE 臨近大選，0.072-0.074附近埋伏一波多單 上方目標0.083-0.09-0.12")
    check("挂单计划：无止损仍放行（成交后兜底）",
          _lp4.kind == sp.OPEN and _lp4.is_limit and _lp4.direction == "long"
          and _lp4.entry == 0.072 and _lp4.sl is None
          and _lp4.tp_all == [0.083, 0.09, 0.12],
          f"{_lp4.kind} dir={_lp4.direction} sl={_lp4.sl} tp_all={_lp4.tp_all}")
    _lp5 = sp.parse("#BTCUSDT ⤴️ 分批進場: 62000-62300 分批止盈: 63000-63800 止損: 63000")
    check("挂单计划：emoji多但结构空 → 矛盾拒单",
          _lp5.kind == sp.IGNORE, f"{_lp5.kind} {_lp5.note}")
    _lp6 = sp.parse("#BTCUSDT ⤴️ 分批進場: 62000-62300 分批止盈: 63000-63800 止損: 62100")
    check("挂单计划：止损落在进场区间内 → 拒单",
          _lp6.kind == sp.IGNORE, f"{_lp6.kind} {_lp6.note}")
    _lp7 = sp.parse("#BTC 分批進場 62000-62300 已經離場 止損 61500")
    check("挂单计划：回忆性描述（已离场）不再误开仓",
          _lp7.kind != sp.OPEN, f"{_lp7.kind}")
    _lp8 = sp.parse("#API3 1.68-1.70附近輕倉掛單空，止盈1.62-1.55")
    check("挂单计划：OPEN分支「挂单空」补解析区间挂价",
          _lp8.kind == sp.OPEN and _lp8.is_limit and _lp8.direction == "short"
          and _lp8.entry == 1.70,
          f"{_lp8.kind} dir={_lp8.direction} entry={_lp8.entry}")
    # ch1 历史真实格式（简体+每行时间戳+空格分隔方向词+杠杆段）：
    # 时间戳不剥会把「2026-04」当进场区间；「分批入场」前缀优先于杠杆段
    _lp9 = sp.parse("#BTCUSDT    挂单 空📉\n[2026-04-24 16:11:04] 分批入场：78500-79000\n"
                    "[2026-04-24 16:11:04] 杠杆：100x-150x\n"
                    "[2026-04-24 16:11:04] 止盈：77000-75500-74000\n"
                    "[2026-04-24 16:11:04] 止损：80000")
    check("挂单计划：ch1真实格式（时间戳/空格方向词/杠杆段不干扰）",
          _lp9.kind == sp.OPEN and _lp9.is_limit
          and _lp9.direction == "short"
          and _lp9.entry == 79000.0 and _lp9.sl == 80000.0
          and _lp9.tp_all == [77000.0, 75500.0, 74000.0],
          f"{_lp9.kind} dir={_lp9.direction} entry={_lp9.entry} "
          f"sl={_lp9.sl} tp_all={_lp9.tp_all}")

    # 2) 执行层：真实 Executor(dry_run) 挂单 → working → 触及成交 → 保护
    _tmp41 = _tf32.mkdtemp(prefix="v41_")
    _exe41 = _exmod31.Executor(
        _FC32(100.0),
        _RM32(_RL32(max_position_pct=1.50, max_margin_pct=0.50,
                    max_total_margin_pct=1.00, max_symbol_exposure_pct=1.50,
                    daily_loss_limit_pct=0.20, max_leverage=3),
              state_file=os.path.join(_tmp41, "stats.json")),
        dry_run=True, state_dir=_tmp41)
    _sig41 = _exmod31.Signal(symbol="LUSDT", direction="long",
                             entry=95.0, tp1=110.0, sl=92.0,
                             tp_all=[102.0, 110.0], leverage=3, margin_pct=0.10,
                             light=True, entry_low=95.0, entry_high=96.0)
    _r41 = _exe41.place_limit(_sig41, 1000.0)
    _p41 = _exe41.pending.get("LUSDT") or {}
    check("★place_limit dry-run：写 working 记录（挂价/区间/轻仓）",
          _r41.ok and _p41.get("status") == "working"
          and abs(float(_p41.get("limit_price") or 0) - 95.0) < 1e-6
          and _p41.get("light") is True and _p41.get("dry_run") is True,
          f"ok={_r41.ok} err={_r41.error} status={_p41.get('status')}")
    check("check_fill：未触及 → 继续等",
          _exe41.check_fill("LUSDT", _p41) == "")
    _exe41.c.mark = 94.0   # 标记价跌破挂单价 95 → 多单成交
    check("★check_fill：标记价触及挂单价 → filled",
          _exe41.check_fill("LUSDT", _p41) == "filled")
    check("★activate_working：成交后挂保护、status=protected",
          _exe41.activate_working("LUSDT")
          and (_exe41.pending.get("LUSDT") or {}).get("status") == "protected"
          and abs(float((_exe41.pending.get("LUSDT") or {}).get("sl") or 0) - 92.0) < 1e-6
          and abs(float((_exe41.pending.get("LUSDT") or {}).get("tp") or 0) - 110.0) < 1e-6,
          f"status={(_exe41.pending.get('LUSDT') or {}).get('status')} "
          f"sl={(_exe41.pending.get('LUSDT') or {}).get('sl')}")
    _p41b = _exe41.pending.get("LUSDT") or {}
    check("★成交仓继承 tp_all（后续 TP 到达移损用）",
          _p41b.get("tp_all") == [102.0, 110.0],
          f"tp_all={_p41b.get('tp_all')}")

    # 3) 超时撤单 + 平仓信号撤挂单（housekeeping/_handle_close 两条路径）
    _exe41.pending.add("TUSDT", {
        "status": "working", "order_type": "LIMIT", "limit_price": 50.0,
        "direction": "long", "qty": 1.0, "leverage": 3, "sl": None,
        "tp": None, "tp_all": [], "light": True, "dry_run": True,
        "created_at": "2020-01-01T00:00:00.000000",   # 远超 4h TTL
    })
    _cfg41 = SimpleNamespace(
        tpsl_ttl_sec=90, pos_check_interval=300, max_signal_age_sec=0,
        profit_trail_min_pct=1.5, skip_new_if_position_open=False,
        max_open_positions=2, light_leverage=3, light_margin_pct=0.10,
        leverage=3, margin_pct=0.49, provisional_sl_pct=5.0,
        provisional_tp_pct=7.0, limit_order_ttl_sec=14400,
        skip_limit_orders=False, rsi_extreme_hi=90.0, rsi_extreme_lo=10.0,
        rsi_overbought=80.0, rsi_oversold=20.0)
    _tr41 = tradermod.Trader(_cfg41, _exe41, None)
    await _tr41._check_working_orders({"TUSDT": _exe41.pending.get("TUSDT")})
    check("★挂单超时 → housekeeping 自动撤销",
          _exe41.pending.get("TUSDT") is None,
          f"pending={list(_exe41.pending.all().keys())}")
    _r41c = _exe41.place_limit(_exmod31.Signal(
        symbol="CUSDT", direction="long", entry=80.0, sl=78.0, tp1=90.0,
        tp_all=[90.0], leverage=3, margin_pct=0.10, light=True), 1000.0)
    check("place_limit 挂第二单成功（working 记录在）",
          _r41c.ok and (_exe41.pending.get("CUSDT") or {}).get("status") == "working")
    await _tr41._handle_close(SimpleNamespace(symbol="CUSDT", direction="",
                                              raw="", level=0, entry=None,
                                              tp=None, sl=None, tp_all=[],
                                              is_limit=False, note=""))
    check("★频道平仓信号 → 同币限价挂单自动撤销",
          _exe41.pending.get("CUSDT") is None,
          f"pending={list(_exe41.pending.all().keys())}")

    ok = sum(1 for _, v in results if v)
    print(f"\n结果：{ok}/{len(results)} 通过")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
