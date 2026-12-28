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
from datetime import datetime, timezone
from typing import Dict, Optional

from config import load_config
from exchange import ExchangeClient, recent_rate_limit, retry
from logger import TradeLog
from market_stream import MarketStream
from strategy import Signal, detect_short_signal, detect_signal, market_regime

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
        # K 线缓存：同一根已收盘 K 线绝不重复请求，多脚本共用 IP 时显著降低权重
        self._ohlcv_cache: Dict[tuple, tuple] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._recover_open_positions()
        self._reconcile_with_exchange()
        self.stream = MarketStream(cfg, self.client)
        self.stream.start()

    def _fetch_price(self, symbol: str) -> Optional[float]:
        """优先 WebSocket 实时价（零权重），未就绪回退 REST。"""
        p = self.stream.get_price(symbol)
        return p if p is not None else retry(lambda: self.client.fetch_price(symbol))

    # ---------- K 线缓存 ----------
    def _fetch_ohlcv_cached(self, symbol: str, timeframe: str, limit: int = 200):
        """优先 WebSocket 本地缓冲（零 REST 权重）；未就绪时回退 REST 并按已收盘 K 线缓存。"""
        ws_data = self.stream.get_ohlcv(symbol, timeframe)
        if ws_data:
            self._cache_hits += 1
            return ws_data[-limit:]
        tf_min = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}.get(timeframe, 1)
        bar_ms = tf_min * 60_000
        closed_bar = (int(time.time() * 1000) // bar_ms) * bar_ms - bar_ms
        key = (symbol, timeframe, limit)
        hit = self._ohlcv_cache.get(key)
        if hit and hit[0] == closed_bar:
            self._cache_hits += 1
            return hit[1]
        data = retry(lambda: self.client.fetch_ohlcv(symbol, timeframe, limit))
        if data:
            data = [k for k in data if k[0] <= closed_bar]
        self._ohlcv_cache[key] = (closed_bar, data)
        self._cache_misses += 1
        return data

    # ---------- 启动恢复 ----------
    def _recover_open_positions(self):
        """重启后从日志恢复未平仓记录，避免重复开仓。"""
        rows = self.log.conn.execute("SELECT * FROM trades WHERE status='open'").fetchall()
        for r in rows:
            self.open_trade_id[r["symbol"]] = r["id"]
            self.open_info[r["symbol"]] = {
                "entry": r["entry"], "stop": r["stop"], "init_stop": r["stop"],
                "target": r["target"], "trail_peak": 0.0,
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
            price = self._fetch_price(symbol) or info["stop"]
            why = "tp_external" if price >= info["target"] else "stop_external"
            log.info("对账：%s 交易所已无仓位（价格 %.6g），按 %s 补记平仓", symbol, price, why)
            self._close(symbol, price, why, time.time(), place_close=False)

    # ---------- 工具 ----------
    def _reset_day_if_needed(self):
        today = time.strftime("%Y-%m-%d")
        if today != self.day:
            self.day = today
            self.trades_today = 0

    def _equity_now(self) -> float:
        """当前权益：模拟盘用初始资金+已实现盈亏；实盘读交易所账户。"""
        if self.cfg.dry_run:
            return self.cfg.total_capital + self.log.summary().get("pnl", 0.0)
        try:
            eq = self.client.equity()
            return eq if eq > 0 else self.cfg.total_capital
        except Exception:  # noqa: BLE001
            return self.cfg.total_capital

    HALVING_DATES = ("2012-11-28", "2016-07-09", "2020-05-11", "2024-04-20", "2028-04-20")

    def _halving_age_months(self, now: float) -> float:
        """距最近一次 BTC 减半的月数（减半时刻由区块高度决定，可提前多年计算）。"""
        ts = now * 1000
        past = [datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000
                for d in self.HALVING_DATES]
        past = [t for t in past if t <= ts]
        return (ts - past[-1]) / (30.4375 * 86_400_000) if past else 0.0

    def _lev_for(self, eq: float) -> float:
        """动态杠杆（bit浪浪 四步走）：按权益分档，档位可通过 .env 调整。"""
        if self.cfg.dyn_lev:
            if eq < self.cfg.dyn_lev_t1:
                return self.cfg.dyn_lev_l1
            if eq < self.cfg.dyn_lev_t2:
                return self.cfg.dyn_lev_l2
            return self.cfg.dyn_lev_l3
        return self.cfg.leverage

    def _margin_for(self, symbol: str) -> float:
        """一份保证金：默认 总资金/parts；复利模式按当前权益/parts；POSITION_SIZE>0 时固定。"""
        if self.cfg.position_size > 0:
            return self.cfg.position_size
        base = self._equity_now() if self.cfg.compound else self.cfg.total_capital
        return max(base, 0.0) / max(1, self.cfg.parts)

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
        eq = self._equity_now()
        lev = self._lev_for(eq)
        margin = self._margin_for(sig.symbol)
        qty = self.client.amount_for(sig.symbol, price, margin, leverage=lev)
        if qty <= 0:
            log.info("[skip] %s 计算数量为 0，跳过", sig.symbol)
            return
        if not self.client.notional_ok(sig.symbol, qty, price):
            log.info("[skip] %s 名义金额 %.2fU 低于交易所最小值 %.2fU，跳过",
                     sig.symbol, qty * price * cs, self.client.min_notional(sig.symbol))
            return
        # 风险检查：按止损计算的理论亏损（注意乘 contract_size；空头止损在上方）
        is_short = sig.side == "short"
        risk = ((sig.stop - price) if is_short else (price - sig.stop)) * qty * cs
        risk_cap = eq * self.cfg.max_risk_per_trade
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
                 margin, lev, risk, risk / eq * 100 if eq > 0 else 0, sig.reason)

        if self.cfg.dry_run:
            trade_id = self.log.open_trade(sig.symbol, sig.side, qty * cs, price, sig.stop, sig.target, sig.reason, mode)
            self.open_trade_id[sig.symbol] = trade_id
            self.open_info[sig.symbol] = {"entry": price, "stop": sig.stop, "init_stop": sig.stop,
                                          "target": sig.target, "trail_peak": 0.0,
                                          "qty": qty * cs, "contracts": qty, "side": sig.side,
                                          "reason": sig.reason}
            self.trades_today += 1
            return

        self.client.set_margin_mode(sig.symbol, "cross")
        self.client.set_leverage(sig.symbol, lev)
        order = retry(lambda: (self.client.open_short(sig.symbol, qty, price) if is_short
                               else self.client.open_long(sig.symbol, qty, price)), default=None)
        if order is None:
            log.error("%s 开仓失败", sig.symbol)
            return
        fill = float(order.get("average") or order.get("price") or price)
        close_side = "buy" if is_short else "sell"
        if is_short:
            stop_price = self.client.round_price_up(sig.symbol, sig.stop)
        else:
            stop_price = self.client.round_price(sig.symbol, sig.stop)
        stop_order = self.client.attach_stop(sig.symbol, qty, stop_price, close_side)
        if stop_order is None:
            log.warning("%s 止损单挂失败，立即市价平仓保护", sig.symbol)
            self.client.close_position(sig.symbol, qty, close_side)
            return
        # from_peak 模式没有固定止盈（让利润奔跑），只有 after_tp 模式才挂止盈单
        if self.cfg.exchange_tp and self.cfg.trail_mode != "from_peak":
            tp_price = self.client.round_price(sig.symbol, sig.target)
            tp_order = self.client.attach_take_profit(sig.symbol, qty, tp_price, close_side)
            if tp_order is None:
                log.warning("%s 止盈单挂失败（止损单已生效），由程序轮询兜底止盈", sig.symbol)
        trade_id = self.log.open_trade(sig.symbol, sig.side, qty * cs, fill, sig.stop, sig.target, sig.reason, mode)
        self.open_trade_id[sig.symbol] = trade_id
        self.open_info[sig.symbol] = {"entry": fill, "stop": sig.stop, "init_stop": sig.stop,
                                      "target": sig.target, "trail_peak": 0.0,
                                      "qty": qty * cs, "contracts": qty, "side": sig.side,
                                      "reason": sig.reason}
        self.trades_today += 1

    # ---------- 持仓管理 ----------
    def _update_trail(self, symbol: str, info: dict, price: float) -> bool:
        """from_peak 模式：达到 trail_after_r 后从极值回撤才平仓（多/空方向相反）。
        返回 True 表示追踪已启用。
        """
        side = info.get("side", "long")
        if side == "short":
            r = info.get("init_stop", info["stop"]) - info["entry"]
            if r <= 0:
                return False
            if info.get("trail_peak", 0.0) <= 0 and price > info["entry"] - self.cfg.trail_after_r * r:
                return False
            base = info["trail_peak"] if info.get("trail_peak", 0.0) > 0 else info["entry"]
            peak = min(base, price)
            info["trail_peak"] = peak
            new_stop = peak * (1 + self.cfg.short_trail_pct)
            if new_stop < info["stop"]:
                info["stop"] = new_stop
            return True
        r = info["entry"] - info.get("init_stop", info["stop"])
        if r <= 0:
            return False
        if info.get("trail_peak", 0.0) <= 0 and price < info["entry"] + self.cfg.trail_after_r * r:
            return False
        peak = max(info.get("trail_peak", info["entry"]), price)
        info["trail_peak"] = peak
        new_stop = peak * (1 - self.cfg.trail_pct)
        if new_stop > info["stop"]:
            info["stop"] = new_stop
        return True

    def _manage(self, symbol: str, price: float, now: float):
        """模拟盘：程序判断止损/止盈（支持 from_peak 追踪，多空方向相反）。"""
        info = self.open_info.get(symbol)
        if not info:
            return
        side = info.get("side", "long")
        if self.cfg.trail_mode == "from_peak":
            if self._update_trail(symbol, info, price):
                hit = (price >= info["stop"]) if side == "short" else (price <= info["stop"])
                if hit:
                    self._close(symbol, info["stop"], "trail", now)
                return
        if side == "short":
            if price >= info["stop"]:
                self._close(symbol, price, "stop", now)
            elif price <= info["target"]:
                self._close(symbol, price, "target", now)
        else:
            if price <= info["stop"]:
                self._close(symbol, price, "stop", now)
            elif price >= info["target"]:
                self._close(symbol, price, "target", now)

    def _manage_live(self, symbol: str, price: float, now: float):
        """实盘/测试网：确认交易所仓位是否已被条件单平掉；from_peak 模式下动态上移止损单。"""
        info = self.open_info[symbol]
        side = info.get("side", "long")
        pos = None
        try:
            pos = self.client.position_for(symbol)
        except Exception:  # noqa: BLE001
            pass
        if pos is None:
            tp_hit = (price <= info["target"]) if side == "short" else (price >= info["target"])
            why = "tp_external" if tp_hit else "stop_external"
            log.info("%s 交易所仓位已平（价格 %.6g），按 %s 记账", symbol, price, why)
            self._close(symbol, price, why, now, place_close=False)
            return

        if self.cfg.trail_mode == "from_peak":
            old_stop = info["stop"]
            if self._update_trail(symbol, info, price):
                hit = (price >= info["stop"]) if side == "short" else (price <= info["stop"])
                if hit:
                    # 追踪止损已触发：撤条件单并市价平仓
                    self._close(symbol, price, "trail", now)
                    return
                # 止损价朝有利方向移动超过 0.15% 才改挂交易所条件单，减少 API 调用
                moved = (info["stop"] < old_stop * 0.9985) if side == "short" else (info["stop"] > old_stop * 1.0015)
                if moved:
                    contracts = info.get("contracts")
                    if contracts:
                        self.client.cancel_all_orders(symbol)
                        if side == "short":
                            new_stop = self.client.round_price_up(symbol, info["stop"])
                            order = self.client.attach_stop(symbol, contracts, new_stop, "buy")
                        else:
                            new_stop = self.client.round_price(symbol, info["stop"])
                            order = self.client.attach_stop(symbol, contracts, new_stop, "sell")
                        if order is not None:
                            log.info("[trail] %s 止损%s移 %.6g -> %.6g (peak=%.6g)",
                                     symbol, "下" if side == "short" else "上", old_stop, new_stop,
                                     info["trail_peak"])
                        else:
                            log.warning("[trail] %s 新止损单挂失败，立即市价平仓保护", symbol)
                            self._close(symbol, price, "trail_guard", now)
            return

        # after_tp 模式：未挂交易所止盈单时程序轮询兜底
        if not self.cfg.exchange_tp and price >= info["target"]:
            self._close(symbol, price, "target", now)

    def _close(self, symbol: str, price: float, why: str, now: float, place_close: bool = True):
        info = self.open_info.get(symbol)
        trade_id = self.open_trade_id.get(symbol)
        if not info or trade_id is None:
            return
        qty_coins = info["qty"]
        side = info.get("side", "long")
        sign = -1.0 if side == "short" else 1.0
        pnl = (price - info["entry"]) * qty_coins * sign
        pnl_pct = (price - info["entry"]) / info["entry"] * sign
        fee = (price + info["entry"]) * qty_coins * self.cfg.fee_rate
        pnl_net = pnl - fee
        if not self.cfg.dry_run:
            self.client.cancel_all_orders(symbol)  # 撤掉剩余的止盈/止损条件单
            contracts = info.get("contracts")
            if place_close and contracts:
                try:
                    self.client.close_position(symbol, contracts, "buy" if side == "short" else "sell")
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
            anchor_ohlcv = self._fetch_ohlcv_cached(self.cfg.anchor_symbol, self.cfg.trend_tf, 120)
            anchor_regime = market_regime([c[4] for c in anchor_ohlcv]) if anchor_ohlcv else "unknown"
        except Exception as e:  # noqa: BLE001
            log.warning("获取锚定行情失败: %s", e)
            anchor_regime = "unknown"

        # 已有持仓：检查价格
        for symbol in list(self.open_info.keys()):
            try:
                price = self._fetch_price(symbol)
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

        in_halving_window = False
        if self.cfg.halving_skip:
            age_m = self._halving_age_months(now)
            in_halving_window = self.cfg.halving_skip_start <= age_m < self.cfg.halving_skip_end
            if in_halving_window and not self.cfg.halving_short:
                log.info("减半周期屏蔽：距上次减半 %.1f 月（%.0f~%.0f 月窗口）-> 休息，不开新仓",
                         age_m, self.cfg.halving_skip_start, self.cfg.halving_skip_end)
                return
            if in_halving_window and self.cfg.halving_short:
                log.info("减半周期空头窗口：距上次减半 %.1f 月（%.0f~%.0f 月）-> 只做空，不做多",
                         age_m, self.cfg.halving_skip_start, self.cfg.halving_skip_end)

        htf_tf = {1440: "1d", 240: "4h", 60: "1h"}.get(self.cfg.htf, f"{self.cfg.htf}m")
        for symbol in self.cfg.symbols:
            if not self._can_open(symbol, now):
                continue
            try:
                ohlcv = self._fetch_ohlcv_cached(symbol, self.cfg.signal_tf, 200)
                trend = self._fetch_ohlcv_cached(symbol, self.cfg.trend_tf, 120)
                if not ohlcv:
                    continue
                htf_closes = None
                if self.cfg.htf > 0:
                    htf_ohlcv = self._fetch_ohlcv_cached(symbol, htf_tf, 120)
                    htf_closes = [k[4] for k in htf_ohlcv] if htf_ohlcv and len(htf_ohlcv) > 60 else None
                    if htf_closes is None:
                        continue
                # 缓存已剔除未收盘 K 线，drop_last=False
                if in_halving_window and self.cfg.halving_short:
                    sig = detect_short_signal(self.cfg, symbol, ohlcv, trend, ts=int(now * 1000),
                                              drop_last=False, htf_closes=htf_closes)
                else:
                    sig = detect_signal(self.cfg, symbol, ohlcv, trend, ts=int(now * 1000),
                                        drop_last=False, htf_closes=htf_closes)
                if sig is None:
                    continue
                price = self._fetch_price(symbol) or sig.entry
                self._open(sig, price, now)
            except Exception as e:  # noqa: BLE001
                log.warning("处理 %s 出错: %s", symbol, e)

        log.info("anchor_regime=%s open=%d trades_today=%d/%d equity=%.2fU cache=%d/%d",
                 anchor_regime, len(self.open_info), self.trades_today,
                 self.cfg.max_trades_per_day, self._equity_now(),
                 self._cache_hits, self._cache_misses)

    def run(self, once: bool = False):
        signal.signal(signal.SIGINT, self._handle_sig)
        if os.name == "nt":
            try:
                signal.signal(signal.SIGBREAK, self._handle_sig)
            except (AttributeError, ValueError):
                pass
        log.info("[start] exchange=%s testnet=%s dry_run=%s symbols=%s patterns=%s "
                 "parts=%s compound=%s dyn_lev=%s htf=%s trail_mode=%s trail_pct=%s "
                 "align_close=%s use_ws=%s capital=%sU",
                 self.cfg.exchange, self.cfg.testnet, self.cfg.dry_run, self.cfg.symbols,
                 self.cfg.patterns, self.cfg.parts, self.cfg.compound, self.cfg.dyn_lev,
                 self.cfg.htf, self.cfg.trail_mode, self.cfg.trail_pct,
                 self.cfg.align_close, self.cfg.use_ws, self.cfg.total_capital)
        last_run_bar = -1
        while not self.stop_flag:
            # 对齐 1m K 线收盘：每根收盘后 +close_delay_sec 才查一次（请求量降 12 倍）
            if self.cfg.align_close and not once:
                now = time.time()
                next_ts = (int(now // 60) + 1) * 60 + self.cfg.close_delay_sec
                while not self.stop_flag and time.time() < next_ts:
                    time.sleep(min(self.cfg.poll_sec, max(0.1, next_ts - time.time())))
                if self.stop_flag:
                    break
                bar = int(time.time() // 60)
                if bar == last_run_bar:
                    continue
                last_run_bar = bar
            try:
                self.run_once()
            except Exception as e:  # noqa: BLE001
                log.error("主循环异常: %s: %s", type(e).__name__, e)
            if once:
                break
            # 多脚本共用 IP 时：读交易所返回的 IP 累计权重，接近阈值主动让路
            if self.cfg.weight_soft_limit > 0:
                used, window = self.client.ip_used_weight()
                if used >= self.cfg.weight_soft_limit:
                    wait = max(30, window // 2)
                    log.warning("[weight] IP 已用权重 %d >= 软上限 %d，主动休眠 %ds 给其他脚本让路",
                                used, self.cfg.weight_soft_limit, wait)
                    time.sleep(wait)
            if not self.cfg.align_close:
                sleep_s = max(self.cfg.poll_sec, 30) if recent_rate_limit(120) else self.cfg.poll_sec
                time.sleep(sleep_s)
        log.info("[stop] 统计: %s | 缓存命中 %d / 请求 %d | ws=%s endpoint=%s reconnects=%d",
                 self.log.summary(), self._cache_hits, self._cache_misses,
                 self.stream.connected, self.stream.active_endpoint, self.stream.reconnects)
        self.stream.stop()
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
