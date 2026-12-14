#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
币安测试网端到端测试：走**真实消息文本 → Trader.on_message 完整链路**。

两种模式，覆盖主网实盘的两条主要路径（都用 bot 真实代码，非 mock）：

  --mode full  （默认）频道信号自带多档止盈止损
      ① 开仓(自带三档止盈+止损) → ② TPSL 改单 → ③ TP1 移损 → ④ 离场平仓

  --mode split  频道先开仓(不带价位，挂兜底)，止盈/止损分两条发
      ① 开仓(兜底保护) → ② 只发止盈(缓存) → ③ 只发止损(补齐→改单)
      → ④ TP2 移损 → ⑤ 离场平仓
      这条测的是 TPSLBuffer 等齐 + 无币种消息归属确认，是真实频道最常见形态。

用法（必须 Python 3.9，工作区 3.13 缺 requests/yaml）：
  BINANCE_PROXY=http://127.0.0.1:7897 py -3.9 testnet_e2e.py --mode split --symbol GRASSUSDT --side short --wait 8
  BINANCE_PROXY=http://127.0.0.1:7897 py -3.9 testnet_e2e.py --mode full  --symbol GRASSUSDT --side short --wait 8

若直连币安未被 418 封，可去掉 BINANCE_PROXY。
"""
# 自动用「脚本所在目录」作为 bot 目录：
# 放进哪个 bot 目录就测哪个，不再硬编码 ch1 路径。
# 从工作区直接运行时，可用 --bot 指定，或设 BOT_DIR 环境变量。
import argparse
import asyncio
import os
import sys
import time

BOT_DIR = os.environ.get("BOT_DIR") or os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BOT_DIR)
os.chdir(BOT_DIR)   # 让 state/ 落在 bot 目录

import signal_parser as sp
from config import load_config
from trader import build, Trader


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def make_notifier():
    """用打印代替真实 TG 推送，测试时不打扰用户"""
    def _send(text):
        log("  📢 " + str(text).replace("\n", " | ")[:200])
    return _send


async def feed(trader, text, msg_id):
    ev = sp.parse(text)
    log(f"  📨 [{ev.kind}] {text.replace(chr(10), ' / ')[:120]}")
    await trader.on_message(text, msg_id)
    await asyncio.sleep(0.5)
    return ev


def calc_prices(mark, side, sl_pct):
    """相对现价算三档止盈 + 止损（空单 TP 在下 / SL 在上）"""
    s = -1 if side == "short" else 1
    tps = [round(mark * (1 + s * p / 100), 7) for p in (3, 5, 8)]
    tps2 = [round(mark * (1 + s * p / 100), 7) for p in (3.5, 5.5, 8.5)]
    sl = round(mark * (1 - s * sl_pct / 100), 7)
    sl2 = round(mark * (1 - s * sl_pct * 0.9 / 100), 7)
    return tps, tps2, sl, sl2


def setup(cfg):
    client, risk, executor, _ = build(cfg)
    executor.notify = make_notifier()
    executor.mailer = None       # 测试不发告警邮件，避免刷屏
    trader = Trader(cfg, executor, make_notifier())
    trader.sim_close = False     # 真实链路，不模拟平仓
    for s in list(executor.pending.all()):
        executor.pending.remove(s)
    return client, executor, trader


def verify(client, executor, trader, sym):
    # 只看本次交易的币种，账户里的历史仓（如测试网那笔全仓 BTC）与本次无关
    poss = client.get_positions(sym)
    oo = client.get_open_orders(sym)
    bal = client.get_balance()
    log("=" * 60)
    log(f"收尾: {sym} 持仓 {len(poss)} 个, 挂单 {len(oo)} 个, "
        f"余额 {bal['total']:.2f} USDT")
    all_pos = client.get_positions()
    for p in all_pos:
        tag = "← 本次" if p["symbol"] == sym else "← 历史遗留(无关)"
        log(f"   持仓: {p['symbol']} {p['side']} {p['amount']} "
            f"(模式 {p.get('margin_type')}) {tag}")
    for o in oo:
        log(f"  ⚠️ 残留挂单: {o}")
    log(f"stats: {trader.stats}")
    ok = (not poss) and (not oo) and trader.stats.get("open", 0) >= 1 \
        and trader.stats.get("close", 0) >= 1
    log("✅ 全链路通过" if ok else "❌ 链路有问题（见上）")
    return 0 if ok else 1


async def run_full(args, client, executor, trader, mark):
    sym, side = args.symbol.upper(), args.side
    tps, tps2, sl, sl2 = calc_prices(mark, side, args.sl_pct)
    tp_str = " ".join(map(str, tps))
    tp_str2 = " ".join(map(str, tps2))
    direction = "现价空" if side == "short" else "现价多"

    log("=" * 60)
    log(f"① 开仓：自带多档止盈止损（测 tp_all 解析 + 真实价位挂单）{' 🟡轻仓模式' if args.light else ''}")
    log("=" * 60)
    light_tail = "（轻仓操作）" if args.light else ""
    await feed(trader, f"#{sym} {direction}{light_tail}\n止盈：{tp_str}\n止损：{sl}", 1)
    log(f"  pending: {executor.pending.get(sym)}")
    await asyncio.sleep(args.wait)

    log("=" * 60)
    log("② 改止盈止损（TPSL 消息 → 撤旧挂新）")
    log("=" * 60)
    await feed(trader, f"#{sym}\n止盈：{tp_str2}\n止损：{sl2}", 2)
    log(f"  pending: {executor.pending.get(sym)}")
    await asyncio.sleep(args.wait)

    log("=" * 60)
    log("③ TP1 到达移损（止损上移到 TP1 外侧，保留 TP3）")
    log("=" * 60)
    await feed(trader, f"#{sym} TP1 止盈减仓拿下", 3)
    log(f"  pending: {executor.pending.get(sym)}")
    await asyncio.sleep(args.wait)

    log("=" * 60)
    log("④ 离场平仓")
    log("=" * 60)
    await feed(trader, f"#{sym} 离场", 4)


async def run_split(args, client, executor, trader, mark):
    sym, side = args.symbol.upper(), args.side
    tps, tps2, sl, sl2 = calc_prices(mark, side, args.sl_pct)
    tp_str2 = " ".join(map(str, tps2))
    direction = "现价空" if side == "short" else "现价多"

    log("=" * 60)
    log(f"① 开仓：不带价位（挂兜底保护，真实频道最常见形态）{' 🟡轻仓' if args.light else ''}")
    log("=" * 60)
    light_tail = "（轻仓操作）" if args.light else ""
    await feed(trader, f"#{sym} {direction}{light_tail}", 1)
    poss = client.get_positions(sym)
    if not poss:
        log("❌ 开仓后查不到持仓，终止")
        return 1
    log(f"  持仓确认: {poss[0]['side']} {abs(poss[0]['amount'])} @ {poss[0]['entry']}")
    log(f"  pending(兜底): {executor.pending.get(sym)}")
    await asyncio.sleep(args.wait)

    log("=" * 60)
    log("② 只发止盈（无币种，TPSLBuffer 缓存等齐）")
    log("=" * 60)
    await feed(trader, f"止盈：{tp_str2}", 2)
    log(f"  buffer: {trader.buf.pending()}")
    log(f"  pending(应仍是兜底): {executor.pending.get(sym)}")
    await asyncio.sleep(args.wait)

    log("=" * 60)
    log("③ 只发止损（补齐 → 归属确认 → 改单）")
    log("=" * 60)
    await feed(trader, f"止损：{sl2}", 3)
    log(f"  buffer: {trader.buf.pending()}")
    log(f"  pending(应已改真实价): {executor.pending.get(sym)}")
    await asyncio.sleep(args.wait)

    log("=" * 60)
    log("④ TP2 到达移损")
    log("=" * 60)
    await feed(trader, f"#{sym} TP2 已抵达", 4)
    log(f"  pending: {executor.pending.get(sym)}")
    await asyncio.sleep(args.wait)

    log("=" * 60)
    log("⑤ 离场平仓")
    log("=" * 60)
    await feed(trader, f"#{sym} 离场", 5)


async def run(args):
    cfg = load_config("config.yaml")
    # 2026-12-14：主网硬拦截。旧版只把 dry_run 改 False，testnet 跟随
    # config.yaml —— 部署完切了 testnet:false 之后再跑本脚本，就是拿真钱
    # 开仓、改单、移损、平仓。脚本名骗人，必须拦住。
    if not cfg.testnet and not getattr(args, "allow_mainnet", False):
        log("=" * 60)
        log("❌ 拒绝执行：当前 config.yaml 是【主网】(testnet: false)")
        log("   本脚本会真实下单（开仓 → 改单 → 移损 → 平仓），")
        log("   在主网运行会动用真实资金。")
        log("   ")
        log("   想验证主网链路请先停服务，确认后加 --allow-mainnet")
        log("=" * 60)
        return 2
    cfg.dry_run = False          # 真实测试网下单（虚拟资金）
    sym = args.symbol.upper()
    log(f"环境: testnet={cfg.testnet}  {cfg.leverage}x  每仓 {cfg.margin_pct*100:.0f}%  "
        f"模式={args.mode}  dry_run={cfg.dry_run}  代理={os.getenv('BINANCE_PROXY') or '直连'}")

    client, executor, trader = setup(cfg)
    mark = client.get_mark_price(sym)
    log(f"{sym} 当前标记价 {mark}")
    log(f"初始余额: {client.get_balance()['total']:.2f} USDT, "
        f"初始持仓: {len(client.get_positions(sym))} 个")

    if args.mode == "split":
        await run_split(args, client, executor, trader, mark)
    else:
        await run_full(args, client, executor, trader, mark)
    return verify(client, executor, trader, sym)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="GRASSUSDT")
    ap.add_argument("--side", default="short", choices=["long", "short"])
    ap.add_argument("--mode", default="full", choices=["full", "split"],
                    help="full=信号自带价位; split=开仓不带价位+TPSL分两条发")
    ap.add_argument("--wait", type=int, default=8, help="每步间隔秒数")
    ap.add_argument("--sl-pct", type=float, default=6.0, help="开仓止损幅度%%")
    ap.add_argument("--light", action="store_true",
                    help="开仓消息带「轻仓」，验证小仓位(2x/10%%)链路")
    # 2026-12-14：主网护栏。脚本名带 testnet，但 testnet 开关是读 config.yaml 的，
    # 主网配置下跑它 = 用真实资金开仓/改单/平仓。必须显式加参数才允许。
    ap.add_argument("--allow-mainnet", action="store_true",
                    help="允许在主网运行（会动用真实资金，慎用）")
    args = ap.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        log("已中断")
        return 1


if __name__ == "__main__":
    sys.exit(main())
