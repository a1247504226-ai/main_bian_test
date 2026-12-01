#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
模拟 10 笔交易：开仓 → 改止盈止损 → TP移损 → 平仓
=======================================================
数据来自两个频道真实历史消息（tg2 五笔 + tg1 五笔，各取最新完整信号）。
全程离线 mock（不连币安、不碰真实资金）。默认**真实等待**：每步等 30 秒，
10 笔 × 4 步 ≈ 20 分钟；日志里的「名义时间线」仍按频道真实节奏显示
（开仓 0m → 改单 3m → TP1 8m → 末档 13m → 离场 18m），但实等缩短便于观察。

用法：
  python 模拟10笔交易.py              # 默认：每步真实等 30 秒，约 20 分钟
  python 模拟10笔交易.py --fast        # 秒级跑完，只验证逻辑（不真实等待）
  python 模拟10笔交易.py --scale 0.1   # 加速10倍（每步等 3 秒，约 2 分钟）

输出：每笔 📨解析 / 📥开仓 / 🔧改单 / 🎯移损 / 📤平仓 完整日志 + 10 笔汇总
"""
import asyncio
import os
import sys
import time
from types import SimpleNamespace
import logging

# ---- 时间模式：默认真实等待 ----
FAST = False
SCALE = 1.0          # 1.0=完全真实；0.1=加速10倍


logging.basicConfig(level=logging.INFO, format="    %(levelname)s %(message)s")

BASE = os.path.dirname(os.path.abspath(__file__))
CH1 = os.path.join(BASE, "telegram下单3X")
CH2 = os.path.join(BASE, "telegram2下单3X")

# 虚拟间隔（秒）
GAP_OPEN_TPSL = 180
GAP_TPSL_TP = 300
GAP_TP_NEXT = 300
GAP_NEXT_CLOSE = 300

# 每步真实等待秒数（用户定：半分钟）。虚拟时钟仍按上面名义分钟推进，
# 但真实等待用这个更短的时长，便于观察又不至于跑几小时。
WAIT_REAL_SEC = 30

# (标签, bot目录, 开仓消息, 止盈止损补发消息, 平仓消息)
TRADES = [
    # ===== tg2 砸鍋賣鐵去炒幣（繁体，市价多+补价）=====
    ("tg2-1 AIO 多", CH2,
     "#AIO 市價多 0.04262",
     "止盈：0.0444-0.04696-0.0515\n止損：0.04092",
     "#AIO 出局"),
    ("tg2-2 INIT 多", CH2,
     "#INIT 市價多 0.10943",
     "止盈：0.1139\n止損：0.1052",
     "#INIT 全部平仓"),
    ("tg2-3 UB 多", CH2,
     "#UB 市價多 0.10519",
     "止盈：0.1094\n止損：0.101",
     "#UB 成本出了"),
    ("tg2-4 ICNT 多", CH2,
     "#ICNT 市價多 0.2302",
     "止盈：0.2396-0.2535-0.278\n止損：0.2209",
     "#ICNT 出局"),
    ("tg2-5 BREV 多", CH2,
     "#BREV 市價多 0.10089",
     "止盈：0.1097-0.1213-0.1365\n止損：0.0922",
     "#BREV 离场"),
    # ===== tg1 傲冠（简体，现价多空+补仓写法）=====
    ("tg1-1 PUMP 多", CH1,
     "#PUMP   现价多（轻仓即可，预留好补仓位）",
     "补仓：0,00345\n止盈：0,00371-0,00383-0,00397\n止损：0,00337",
     "#PUMP 出局"),
    ("tg1-2 INIT 多", CH1,
     "#INIT     现价多（波动大，轻仓即可）",
     "止盈：0,1214-0,12733-0,1323\n止损：0,106",
     "#INIT 全部平仓"),
    ("tg1-3 IDOL 空", CH1,
     "#IDOL     现价空（左侧摸顶，轻仓即可）",
     "止盈：0,0364-0,0337-0,03095\n止损：0,042",
     "#IDOL 出局"),
    ("tg1-4 UAI 多", CH1,
     "#UAI  现价多  （轻仓尝试）",
     "入场价：0.0392附近\n止盈：0.0425-0.0455\n止损：0.03655",
     "#UAI 成本出了"),
    ("tg1-5 CROSS 空", CH1,
     "#CROSS   现价空（左侧摸顶，轻仓尝试即可，预留好补仓位）",
     "补仓：0,159\n止盈：0,14185-0,135-0,128\n止损：0,163",
     "#CROSS 全部止盈拿下！"),
]


def wait_sec(real_sec: int, label: str):
    """真实等待 real_sec 秒（FAST 模式跳过），每 15 秒报一次进度。"""
    if FAST:
        return real_sec
    wait = real_sec * SCALE
    if wait <= 0:
        return real_sec
    started = time.time()
    end = started + wait
    nxt = started + min(15, wait)
    print("    ⏳ 等待 %s：%.0f 秒" % (label, wait), flush=True)
    while time.time() < end:
        now = time.time()
        if now >= nxt:
            print("       … 还需 %.0f 秒（%.0f%%）" %
                  (end - now, (now - started) / wait * 100), flush=True)
            nxt += 15
        time.sleep(min(1.0, end - time.time()))
    print("    ✅ %s 时间到（实等 %.0f 秒）" % (label, time.time() - started), flush=True)
    return real_sec

def load_bot(bot_dir):
    """干净地加载一个 bot 目录的模块（两频道同名模块会冲突，先清缓存）"""
    for m in ("signal_parser", "executor", "risk", "config", "trader",
              "binance_futures", "notify", "mailer"):
        sys.modules.pop(m, None)
    sys.path.insert(0, bot_dir)
    os.chdir(bot_dir)
    import signal_parser as sp
    from config import load_config
    import trader as tm
    cfg = load_config(os.path.join(bot_dir, "config.yaml"))
    return sp, tm, cfg


class FakePending:
    def __init__(self): self._d = {}
    def add(self, k, v): self._d[k.upper()] = dict(v)
    def get(self, k): return dict(self._d[k.upper()]) if k.upper() in self._d else None
    def all(self): return {k: dict(v) for k, v in self._d.items()}
    def provisional(self): return self.all()
    def remove(self, k): self._d.pop(k.upper(), None)
    def on_disk(self, k): return True
    def stale(self, m): return []


class FakeEx:
    """最小执行器：记录 open/amend/close 动作，不连币安"""
    dry_run = True
    def __init__(self):
        self.pending = FakePending()
        self.dry = SimpleNamespace(
            all=lambda: [], add=lambda p: None, remove=lambda s: None)
        self.actions = []
        self.c = SimpleNamespace(
            get_positions=lambda s=None: [],
            get_mark_price=lambda s: 1.0,
            get_balance=lambda **k: {"total": 1000.0})
        self.risk = SimpleNamespace(
            check_open=lambda **k: None,
            record_trade=lambda p, b: None,
            summary=lambda: "")
    def _critical(self, *a, **k): pass
    def _alert(self, *a, **k): pass
    def _notify_open(self, *a, **k): pass
    def _notify_close(self, *a, **k): pass
    def open(self, sig):
        self.actions.append(("OPEN", sig.symbol, sig.direction, list(sig.tp_all or [])))
        entry = getattr(self, "_fake_entry", None) or sig.entry or 1.0
        self.pending.add(sig.symbol, {
            "status": "protected" if (sig.tp1 and sig.sl) else "provisional",
            "direction": sig.direction, "entry": entry,
            "tp": sig.tp1, "sl": sig.sl, "tp_all": list(sig.tp_all or []),
        })
        return SimpleNamespace(ok=True, error="")
    def amend_protection(self, sym, tp, sl, tp_all=None, relaxed=False):
        self.actions.append(("AMEND", sym, tp, sl, relaxed))
        p = self.pending.get(sym) or {}
        p.update({"tp": tp, "sl": sl, "tp_all": list(tp_all or []),
                  "status": "protected"})
        self.pending.add(sym, p)
        return SimpleNamespace(ok=True, error="")
    def close(self, sym, reason=""):
        self.actions.append(("CLOSE", sym, reason))
        if self.pending.get(sym):
            self.pending.remove(sym)
        return SimpleNamespace(ok=True, error="")


async def run_one(label, bot_dir, open_msg, tpsl_msg, close_msg):
    sp, tm, cfg = load_bot(bot_dir)
    cfg.skip_new_if_position_open = False
    cfg.skip_limit_orders = True
    cfg.max_signal_age_sec = 0
    ex = FakeEx()
    t = tm.Trader(cfg, ex, None)
    t.sim_close = False
    t.replay_close_on_last = False
    clock = [1000.0]   # 虚拟时钟从 1000 秒起，避开 30 秒重复下单冷却
    t._now = lambda: clock[0]

    print("\n" + "=" * 74)
    print("【%s】  %s" % (label, os.path.basename(bot_dir)))
    print("=" * 74)

    # 真实盘里 executor 用「实际成交价」当 entry；模拟时从补价消息反推一个
    # 合理 entry（补仓价 / 或 tp 与 sl 之间），避免占位 entry=1.0 让校验误拒。
    import re as _re
    m_entry = _re.search(r"(?:补仓|入场价|进场)\s*[:：]?\s*([\d.,]+)", tpsl_msg)
    m_tp = _re.search(r"止盈\s*[:：]?\s*([\d.,]+)", tpsl_msg)
    m_sl = _re.search(r"止损\s*[:：]?\s*([\d.,]+)", tpsl_msg)
    def _f(x):
        try: return float(x.replace(",", "."))
        except Exception: return None
    fake_entry = _f(m_entry.group(1)) if m_entry else None
    if not fake_entry and m_tp and m_sl:
        a, b = _f(m_tp.group(1)), _f(m_sl.group(1))
        fake_entry = (a + b) / 2 if (a and b) else None
    if fake_entry:
        ex.pending.add(sp.normalize_symbol(sp.extract_symbol(open_msg)) or "X",
                       {"direction": "long", "entry": fake_entry})
        # 让 open 用这个 entry：在 open 消息解析后由 FakeEx.open 读取
        ex._fake_entry = fake_entry

    async def feed(text, gap=0):
        if gap:
            wait_sec(WAIT_REAL_SEC, "下一步消息")
        clock[0] += gap
        await t.on_message(text, msg_id=int(clock[0] * 1000))

    # 1) 开仓（t=0）
    await feed(open_msg, 0)
    # 2) 补止盈止损（+3分钟）
    await feed(tpsl_msg, GAP_OPEN_TPSL)
    # 3) TP1 到达（+5分钟）——带币种，归属明确，走真实 _handle_tp_hit
    wait_sec(WAIT_REAL_SEC, "TP1 到达")
    clock[0] += GAP_TPSL_TP
    sym = sp.extract_symbol(open_msg)
    norm = sp.normalize_symbol(sym) if sym else ""
    if norm:
        await t._handle_tp_hit(sp.ParsedEvent(sp.TP_HIT, symbol=norm, level=1,
                                              raw="第一止盈拿下（模拟）"))
    # 4) 末档到达（+5分钟）——模拟频道喊 TP3，验证钳制到实际末档
    wait_sec(WAIT_REAL_SEC, "末档到达")
    clock[0] += GAP_TP_NEXT
    if norm:
        await t._handle_tp_hit(sp.ParsedEvent(sp.TP_HIT, symbol=norm, level=3,
                                              raw="第三止盈拿下（模拟）"))
    # 5) 离场（+5分钟）
    await feed(close_msg, GAP_NEXT_CLOSE)

    print("  ⏱  名义时间线：开仓 0m → 改单 3m → TP1 8m → 末档 13m → 离场 18m（每步实等 %ds）" % WAIT_REAL_SEC)
    acts = " → ".join(a[0] for a in ex.actions)
    print("  📋  动作链：%s" % (acts or "（无）"))
    return ex.actions


async def main():
    global FAST, SCALE
    # 命令行：--fast 秒级验证 / --scale N 加速 N 倍（默认完全按 WAIT_REAL_SEC 真实等）
    if "--fast" in sys.argv:
        FAST = True
    if "--scale" in sys.argv:
        try:
            SCALE = float(sys.argv[sys.argv.index("--scale") + 1])
        except Exception:
            pass
    # 确保日志显式输出到 stdout（bot 模块加载时可能重配 logging）
    fmt = logging.Formatter("    %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    # 子 logger 不挂 handler、只向上冒泡，避免每条重复两遍
    for name in ("trader", "executor", "risk", "binance_futures"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.INFO)
        lg.propagate = True
        for h in list(lg.handlers):
            lg.removeHandler(h)
    print("模拟 10 笔交易（离线虚拟盘）：开仓 → 改止盈止损 → TP移损 → 平仓")
    if FAST:
        print("模式：--fast 秒级（不真实等待，仅验证逻辑）")
    else:
        print("模式：每步真实等待 %s 秒（%s），10 笔约 %s 分钟" %
              (int(WAIT_REAL_SEC * SCALE),
               "完全真实" if SCALE == 1.0 else "加速 %.0f 倍" % (1 / SCALE),
               round(WAIT_REAL_SEC * SCALE * 4 * 10 / 60, 1)))
    all_actions = []
    for label, bot_dir, o, s, c in TRADES:
        try:
            acts = await run_one(label, bot_dir, o, s, c)
            all_actions.extend(acts)
        except Exception as e:
            print("\n【%s】❌ 模拟异常：%s: %s" % (label, type(e).__name__, e))
    from collections import Counter
    print("\n" + "=" * 74)
    print("10 笔汇总（动作次数）：", dict(Counter(a[0] for a in all_actions)))
    print("=" * 74)


if __name__ == "__main__":
    asyncio.run(main())
