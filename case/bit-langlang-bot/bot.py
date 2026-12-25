"""自动化交易主循环。

用法：
  python bot.py --check             # 自检：行情连通性、账户、标的可交易性
  python bot.py --once              # 只跑一轮（默认 DRY_RUN=1，不下真单）
  python bot.py                     # 常驻循环（模拟盘/测试网）
  python bot.py --live              # 真实下单（需同时设置环境变量 DRY_RUN=0 ALLOW_LIVE=1）
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import time
from typing import Dict, Optional

from config import load_config
from exchange import ExchangeClient, retry
from logger import TradeLog
from strategy import Signal, detect_signal, market_regime

log = logging.getLogger("bot")


def setup_logging(log_dir: str) -> None:
    """同时输出到控制台和 logs/bot.log。"""
    os.makedirs(log_dir, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    fh = logging.FileHandler(os.path.join(log_dir, "bot.log"), encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)


class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.client = ExchangeClient(cfg)
        self.log = TradeLog(cfg.log_dir)
        self.stop_flag = False
        self.last_trade_ts: Dict[str, float] = {}
        self.trades_today = 0
        self.day = time.strftime("%Y-%m-%d")
        self.open_trade_id: Dict[str, int] = {}
        self.open_info: Dict[str, dict] = {}
        self._recover_open_positions()
        self._reconcile_with_exchange()

    # ---------- 启动恢复 ----------
    def _recover_open_positions(self):
        """重启后从日志恢复未平仓记录，避免重复开仓。"""
        rows = self.log.conn.execute("SELECT * FROM trades WHERE status='open'").fetchall()
        for r in rows:
            self.open_trade_id[r["symbol"]] = r["id"]
            self.open_info[r["symbol"]] = {
                "entry": r["entry"], "stop": r["stop"], "target": r["target"],
                "qty": r["qty"], "side": r["side"], "reason": r["reason"],
            }
            log.info("恢复未平仓记录: %s #%s entry=%s stop=%s", r["symbol"], r["id"], r["entry"], r["stop"])

    def _reconcile_with_exchange(self):
        """对账：日志里有 open 但交易所已无仓位（被止损/止盈单平掉），按最新价补记平仓。"""
        if self.cfg.dry_run or not self.open_info:
            return
        for symbol in list(self.open_info.keys()):
            try:
                pos = self.client.position_for(symbol)
            except Exception as e:  # noqa: BLE001
                log.warning("对账失败 %s: %s", symbol, e)
                continue
            if pos is not None:
                continue
            info = self.open_info[symbol]
            price = retry(lambda: self.client.fetch_price(symbol), default=info["stop"]) or info["stop"]
            why = "tp_external" if price >= info["target"] else "stop_external"
            log.info("对账：%s 交易所已无仓位（价格 %.6g），按 %s 补记平仓", symbol, price, why)
            self._close(symbol, price, why, time.time(), place_close=False)

    # ---------- 工具 ----------
    def _reset_day_if_needed(self):
        today = time.strftime("%Y-%m-%d")
        if today != self.day:
            self.day = today
            self.trades_today = 0

    def _margin_for(self, symbol: str) -> float:
        """三等份资金：总资金 / 3 作为一份保证金；若配置了 POSITION_SIZE 则用固定值。"""
        if self.cfg.position_size > 0:
            return self.cfg.position_size
        return self.cfg.total_capital / 3.0

    def _can_open(self, symbol: str, now: float) -> bool:
        self._reset_day_if_needed()
        if self.trades_today >= self.cfg.max_trades_per_day:
            return False
        if len(self.open_info) >= self.cfg.max_open_positions:
            return False
        if symbol in self.open_info:
            return False
        if now - self.last_trade_ts.get(symbol, 0) < self.cfg.cooldown_sec:
            return False
        return True

    # ---------- 开仓 ----------
    def _open(self, sig: Signal, price: float, now: float):
        cs = self.client.contract_size(sig.symbol)  # 合约面值：张数 × 面值 = 币数
        margin = self._margin_for(sig.symbol)
        qty = self.client.amount_for(sig.symbol, price, margin)
        if qty <= 0:
            log.info("[skip] %s 计算数量为 0，跳过", sig.symbol)
            return
        if not self.client.notional_ok(sig.symbol, qty, price):
            log.info("[skip] %s 名义金额 %.2fU 低于交易所最小值 %.2fU，跳过",
                     sig.symbol, qty * price * cs, self.client.min_notional(sig.symbol))
            return
        # 风险检查：按止损计算的理论亏损（注意乘 contract_size）
        risk = (price - sig.stop) * qty * cs
        risk_cap = self.cfg.total_capital * self.cfg.max_risk_per_trade
        if risk > risk_cap:
            log.info("[skip] %s 单笔风险 %.2fU 超过上限 %.2fU，跳过", sig.symbol, risk, risk_cap)
            return
        # 追价保护：现价相对信号价偏离过大时放弃，避免滑点吃掉止损空间
        if sig.entry > 0 and abs(price - sig.entry) / sig.entry > self.cfg.max_entry_dev:
            log.info("[skip] %s 现价 %.6g 偏离信号价 %.6g 超过 %.2f%%，放弃追价",
                     sig.symbol, price, sig.entry, self.cfg.max_entry_dev * 100)
            return

        mode = "LIVE" if not self.cfg.dry_run else ("TESTNET" if self.cfg.testnet else "PAPER")
        log.info("[signal] %s %s pattern=%s entry=%.6g stop=%.6g target=%.6g qty=%s(%s张) "
                 "margin=%.2fU lev=%sx risk=%.2fU(%.2f%%) | %s",
                 sig.symbol, sig.side, sig.pattern, price, sig.stop, sig.target, qty * cs, qty,
                 margin, self.cfg.leverage, risk, risk / self.cfg.total_capital * 100, sig.reason)

        if self.cfg.dry_run:
            trade_id = self.log.open_trade(sig.symbol, sig.side, qty * cs, price, sig.stop, sig.target, sig.reason, mode)
            self.open_trade_id[sig.symbol] = trade_id
            self.open_info[sig.symbol] = {"entry": price, "stop": sig.stop, "target": sig.target,
                                          "qty": qty * cs, "contracts": qty, "side": sig.side,
                                          "reason": sig.reason}
            self.trades_today += 1
            return

        self.client.set_margin_mode(sig.symbol, "cross")
        self.client.set_leverage(sig.symbol, self.cfg.leverage)
        order = retry(lambda: self.client.open_long(sig.symbol, qty, price), default=None)
        if order is None:
            log.error("%s 开仓失败", sig.symbol)
            return
        fill = float(order.get("average") or order.get("price") or price)
        stop_price = self.client.round_price(sig.symbol, sig.stop)
        stop_order = self.client.attach_stop(sig.symbol, qty, stop_price, "sell")
        if stop_order is None:
            log.warning("%s 止损单挂失败，立即市价平仓保护", sig.symbol)
            self.client.close_position(sig.symbol, qty, "sell")
            return
        tp_order = None
        if self.cfg.exchange_tp:
            tp_price = self.client.round_price(sig.symbol, sig.target)
            tp_order = self.client.attach_take_profit(sig.symbol, qty, tp_price, "sell")
            if tp_order is None:
                log.warning("%s 止盈单挂失败（止损单已生效），由程序轮询兜底止盈", sig.symbol)
        trade_id = self.log.open_trade(sig.symbol, sig.side, qty * cs, fill, sig.stop, sig.target, sig.reason, mode)
        self.open_trade_id[sig.symbol] = trade_id
        self.open_info[sig.symbol] = {"entry": fill, "stop": sig.stop, "target": sig.target,
                                      "qty": qty * cs, "contracts": qty, "side": sig.side,
                                      "reason": sig.reason}
        self.trades_today += 1

    # ---------- 持仓管理 ----------
    def _manage(self, symbol: str, price: float, now: float):
        """模拟盘：程序判断止损/止盈。实盘：交易所条件单已挂，这里只做兜底。"""
        info = self.open_info.get(symbol)
        if not info:
            return
        entry, stop, target = info["entry"], info["stop"], info["target"]
        if price <= stop:
            self._close(symbol, price, "stop", now)
        elif price >= target:
            self._close(symbol, price, "target", now)

    def _manage_live(self, symbol: str, price: float, now: float):
        """实盘/测试网：确认交易所仓位是否已被条件单平掉；未挂止盈单时程序兜底止盈。"""
        info = self.open_info[symbol]
        pos = None
        try:
            pos = self.client.position_for(symbol)
        except Exception:  # noqa: BLE001
            pass
        if pos is None:
            why = "tp_external" if price >= info["target"] else "stop_external"
            log.info("%s 交易所仓位已平（价格 %.6g），按 %s 记账", symbol, price, why)
            self._close(symbol, price, why, now, place_close=False)
            return
        # 未挂交易所止盈单（exchange_tp=0 或挂单失败）时，程序轮询兜底
        if not self.cfg.exchange_tp and price >= info["target"]:
            self._close(symbol, price, "target", now)

    def _close(self, symbol: str, price: float, why: str, now: float, place_close: bool = True):
        info = self.open_info.get(symbol)
        trade_id = self.open_trade_id.get(symbol)
        if not info or trade_id is None:
            return
        qty_coins = info["qty"]
        pnl = (price - info["entry"]) * qty_coins
        pnl_pct = (price - info["entry"]) / info["entry"]
        fee = (price + info["entry"]) * qty_coins * self.cfg.fee_rate
        pnl_net = pnl - fee
        if not self.cfg.dry_run:
            self.client.cancel_all_orders(symbol)  # 撤掉剩余的止盈/止损条件单
            contracts = info.get("contracts")
            if place_close and contracts:
                try:
                    self.client.close_position(symbol, contracts, "sell")
                except Exception as e:  # noqa: BLE001
                    log.warning("%s 平仓失败: %s", symbol, e)
        self.log.close_trade(trade_id, price, pnl_net, pnl_pct, fee)
        log.info("[close] %s %s exit=%.6g pnl=%+.2fU (%+.2f%%)", symbol, why, price, pnl_net, pnl_pct * 100)
        self.open_info.pop(symbol, None)
        self.open_trade_id.pop(symbol, None)
        self.last_trade_ts[symbol] = now  # 冷却从平仓时刻开始算

    # ---------- 主循环 ----------
    def run_once(self):
        now = time.time()
        self._reset_day_if_needed()

        # 市场阶段
        try:
            anchor_ohlcv = retry(lambda: self.client.fetch_ohlcv(self.cfg.anchor_symbol, self.cfg.trend_tf, 120))
            anchor_regime = market_regime([c[4] for c in anchor_ohlcv]) if anchor_ohlcv else "unknown"
        except Exception as e:  # noqa: BLE001
            log.warning("获取锚定行情失败: %s", e)
            anchor_regime = "unknown"

        # 已有持仓：检查价格
        for symbol in list(self.open_info.keys()):
            try:
                price = retry(lambda: self.client.fetch_price(symbol))
                if price is None:
                    continue
                if self.cfg.dry_run:
                    self._manage(symbol, price, now)
                else:
                    self._manage_live(symbol, price, now)
            except Exception as e:  # noqa: BLE001
                log.warning("管理持仓 %s 出错: %s", symbol, e)

        # 新信号
        level = {"winter": 0, "autumn": 1, "spring": 2, "summer": 3}.get(anchor_regime, 2)
        if level < self.cfg.min_regime + 1:
            log.info("anchor=%s regime=%s < MIN_REGIME=%d -> 休息，不开新仓",
                     self.cfg.anchor_symbol, anchor_regime, self.cfg.min_regime)
            return

        for symbol in self.cfg.symbols:
            if not self._can_open(symbol, now):
                continue
            try:
                ohlcv = retry(lambda: self.client.fetch_ohlcv(symbol, self.cfg.signal_tf, 200))
                trend = retry(lambda: self.client.fetch_ohlcv(symbol, self.cfg.trend_tf, 120))
                if not ohlcv:
                    continue
                # drop_last=True：剔除未收盘的最后一根，只用已收盘 K 线判断
                sig = detect_signal(self.cfg, symbol, ohlcv, trend, ts=int(now * 1000), drop_last=True)
                if sig is None:
                    continue
                price = retry(lambda: self.client.fetch_price(symbol)) or sig.entry
                self._open(sig, price, now)
            except Exception as e:  # noqa: BLE001
                log.warning("处理 %s 出错: %s", symbol, e)

        log.info("anchor_regime=%s open=%d trades_today=%d/%d",
                 anchor_regime, len(self.open_info), self.trades_today, self.cfg.max_trades_per_day)

    def run(self, once: bool = False):
        signal.signal(signal.SIGINT, self._handle_sig)
        if os.name == "nt":
            try:
                signal.signal(signal.SIGBREAK, self._handle_sig)
            except (AttributeError, ValueError):
                pass
        log.info("[start] exchange=%s testnet=%s dry_run=%s symbols=%s patterns=%s leverage=%sx capital=%sU",
                 self.cfg.exchange, self.cfg.testnet, self.cfg.dry_run, self.cfg.symbols,
                 self.cfg.patterns, self.cfg.leverage, self.cfg.total_capital)
        while not self.stop_flag:
            try:
                self.run_once()
            except Exception as e:  # noqa: BLE001
                log.error("主循环异常: %s: %s", type(e).__name__, e)
            if once:
                break
            time.sleep(self.cfg.poll_sec)
        log.info("[stop] 统计: %s", self.log.summary())
        self.log.close()

    def _handle_sig(self, *args):
        self.stop_flag = True
        log.info("收到退出信号，等待当前轮结束...")


def main():
    p = argparse.ArgumentParser(description="Bit浪浪策略自动化交易机器人")
    p.add_argument("--live", action="store_true", help="真实下单（需同时设置环境变量 DRY_RUN=0 ALLOW_LIVE=1）")
    p.add_argument("--once", action="store_true", help="只跑一轮")
    p.add_argument("--check", action="store_true", help="自检：行情连通性、账户、标的")
    p.add_argument("--symbols", default="", help="覆盖 SYMBOLS，逗号分隔，如 BTC/USDT:USDT,ETH/USDT:USDT")
    p.add_argument("--pattern", default="", help="覆盖 PATTERNS，如 box_breakout 或 momentum_launch")
    args = p.parse_args()

    if args.live:
        os.environ["DRY_RUN"] = "0"
        os.environ["ALLOW_LIVE"] = "1"
    if args.symbols:
        os.environ["SYMBOLS"] = args.symbols
    if args.pattern:
        os.environ["PATTERNS"] = args.pattern
    cfg = load_config()
    if not args.live:
        cfg.dry_run = True

    setup_logging(cfg.log_dir)
    if args.check:
        ok = ExchangeClient(cfg).check(cfg.symbols)
        raise SystemExit(0 if ok else 1)
    Bot(cfg).run(once=args.once)


if __name__ == "__main__":
    main()
