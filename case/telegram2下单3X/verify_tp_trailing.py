#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证阶梯移动止损 + 末档追踪止盈（用户 2026-11-22 定稿）。

多单 tp=[100,105,110], entry=95, sl=90:
  TP1 → 止损 99.5,   止盈 110（TP3 不动）,      tp_all 不变
  TP2 → 止损 104.475, 止盈 111.1（TP3×1.01）,  tp_all 不变
  TP3 → 止损 109.45, 止盈 112.211（111.1×1.01）, tp_all 不变

单档 tp=[110]:
  TP1 → 视为末档 → 止损 109.45, 止盈 111.1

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

    ok = sum(1 for _, v in results if v)
    print(f"\n结果：{ok}/{len(results)} 通过")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
