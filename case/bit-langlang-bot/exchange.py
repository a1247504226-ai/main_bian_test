"""交易所适配层：统一 ccxt 的 binanceusdm / okx 测试网与实盘调用。"""
from __future__ import annotations

import math
import re
import time
from typing import Dict, List, Optional

import ccxt

from config import Config


class ExchangeClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.ex = self._build()
        self.markets_loaded = False

    # ---------- 构建客户端 ----------
    def _build(self):
        common = {
            "enableRateLimit": True,
            "timeout": 20000,
            "apiKey": self.cfg.api_key,
            "secret": self.cfg.api_secret,
            "options": {"defaultType": "swap"},
        }
        # 主动降速：ccxt 默认 50ms，主网多实例共用 IP 时容易触发 429，放宽到 200ms
        ex = None
        name = self.cfg.exchange.lower()
        if name in ("binanceusdm", "binance", "binance_futures"):
            ex = ccxt.binanceusdm(common)
            if self.cfg.testnet:
                # Binance U 本位测试网
                ex.set_sandbox_mode(True)
                ex.urls["api"]["fapiPublic"] = self.cfg.testnet_fapi
                ex.urls["api"]["fapiPublicV2"] = self.cfg.testnet_fapi.replace("/fapi/v1", "/fapi/v2")
                ex.urls["api"]["fapiPublicV3"] = self.cfg.testnet_fapi.replace("/fapi/v1", "/fapi/v3")
        elif name == "okx":
            ex = ccxt.okx(common)
            if self.cfg.testnet:
                ex.set_sandbox_mode(True)
                if self.cfg.testnet_okx_header:
                    ex.headers["x-simulated-trading"] = "1"
        else:
            raise SystemExit(f"不支持的交易所: {self.cfg.exchange}")
        ex.rateLimit = max(int(ex.rateLimit or 50), int(self.cfg.min_request_ms))
        return ex

    # ---------- 市场信息 ----------
    def load_markets(self):
        if not self.markets_loaded:
            self.ex.load_markets()
            self.markets_loaded = True

    def market(self, symbol: str) -> dict:
        self.load_markets()
        return self.ex.market(symbol)

    def fetch_ohlcv(self, symbol: str, timeframe: str, limit: int = 200) -> List[List[float]]:
        return self.ex.fetch_ohlcv(symbol, timeframe, limit=limit)

    def fetch_price(self, symbol: str) -> float:
        t = self.ex.fetch_ticker(symbol)
        return float(t["last"])

    # ---------- 账户与仓位 ----------
    def equity(self) -> float:
        bal = self.ex.fetch_balance()
        total = bal.get("total", {}).get("USDT")
        if total:
            return float(total)
        info = bal.get("info", {})
        if isinstance(info, dict):
            for key in ("totalWalletBalance", "totalEquity", "equity"):
                if key in info:
                    try:
                        return float(info[key])
                    except (TypeError, ValueError):
                        pass
        return 0.0

    def positions(self) -> List[dict]:
        try:
            return self.ex.fetch_positions()
        except Exception:
            return []

    def position_for(self, symbol: str) -> Optional[dict]:
        for p in self.positions():
            if p.get("symbol") == symbol and float(p.get("contracts") or 0) != 0:
                return p
        return None

    # ---------- 下单 ----------
    def set_leverage(self, symbol: str, leverage: float):
        try:
            self.ex.set_leverage(leverage, symbol)
        except Exception as e:
            print(f"[warn] set_leverage {symbol} x{leverage} 失败: {e}")

    def set_margin_mode(self, symbol: str, mode: str = "cross"):
        try:
            self.ex.set_margin_mode(mode, symbol)
        except Exception as e:
            # 已经是该模式时交易所会报错，忽略
            print(f"[warn] set_margin_mode {symbol} {mode}: {e}")

    def amount_for(self, symbol: str, price: float, margin_usdt: float, leverage: Optional[float] = None) -> float:
        """按保证金与杠杆计算下单数量（合约张数），并按精度取整。"""
        self.load_markets()
        m = self.market(symbol)
        contract_size = float(m.get("contractSize") or 1.0)
        lev = float(leverage) if leverage else self.cfg.leverage
        notional = margin_usdt * lev
        amount = notional / (price * contract_size)
        precision = m.get("precision", {}).get("amount")
        if precision:
            amount = float(self.ex.amount_to_precision(symbol, amount))
        if amount <= 0:
            return 0.0
        return amount

    def contract_size(self, symbol: str) -> float:
        """合约面值（每张代表多少币）。币安 U 本位多数为 1，但必须按市场信息取。"""
        return float(self.market(symbol).get("contractSize") or 1.0)

    def min_notional(self, symbol: str) -> float:
        """交易所要求的最小下单名义金额（U），拿不到时返回 0。"""
        try:
            limits = self.market(symbol).get("limits", {})
            cost_min = (limits.get("cost") or {}).get("min")
            return float(cost_min) if cost_min else 0.0
        except Exception:
            return 0.0

    def notional_ok(self, symbol: str, amount: float, price: float) -> bool:
        min_cost = self.min_notional(symbol)
        if min_cost <= 0:
            return True
        return amount * price * self.contract_size(symbol) >= min_cost

    def open_long(self, symbol: str, amount: float, price: float) -> Optional[dict]:
        """市价开多，返回订单。"""
        return self.ex.create_order(symbol, "market", "buy", amount)

    def open_short(self, symbol: str, amount: float, price: float) -> Optional[dict]:
        """市价开空，返回订单。"""
        return self.ex.create_order(symbol, "market", "sell", amount)

    def stop_price_tick(self, symbol: str) -> float:
        """止损价的最小变动单位（tick），用于把止损价对齐到交易所允许的价格。"""
        self.load_markets()
        m = self.market(symbol)
        tick = m.get("precision", {}).get("price")
        if tick is None:
            return 0.0
        if isinstance(tick, float) and tick < 1:
            return tick
        return 10 ** (-int(tick))

    def round_price(self, symbol: str, price: float) -> float:
        """把价格向下取整到 tick，保证多头止损价不会高于计算值。"""
        tick = self.stop_price_tick(symbol)
        if tick <= 0:
            return price
        return (int(price / tick)) * tick

    def round_price_up(self, symbol: str, price: float) -> float:
        """把价格向上取整到 tick，保证空头止损价不会低于计算值。"""
        tick = self.stop_price_tick(symbol)
        if tick <= 0:
            return price
        return (int(price / tick) + 1) * tick

    def attach_stop(self, symbol: str, amount: float, stop_price: float, side: str = "sell") -> Optional[dict]:
        """在交易所挂条件止损单（reduceOnly），进程挂掉也能生效。"""
        params = {"stopPrice": stop_price, "reduceOnly": True, "type": "STOP_MARKET"}
        try:
            return self.ex.create_order(symbol, "STOP_MARKET", side, amount, None, params)
        except Exception as e:
            print(f"[warn] attach_stop 失败 {symbol} stop={stop_price}: {e}")
            # 退回普通条件单接口
            try:
                return self.ex.create_order(symbol, "stop_market", side, amount, None, {"stopPrice": stop_price, "reduceOnly": True})
            except Exception as e2:
                print(f"[error] attach_stop 二次失败 {symbol}: {e2}")
                return None

    def attach_take_profit(self, symbol: str, amount: float, tp_price: float, side: str = "sell") -> Optional[dict]:
        """在交易所挂条件止盈单（reduceOnly），与止损单成对出现。"""
        params = {"stopPrice": tp_price, "reduceOnly": True, "type": "TAKE_PROFIT_MARKET"}
        try:
            return self.ex.create_order(symbol, "TAKE_PROFIT_MARKET", side, amount, None, params)
        except Exception as e:
            print(f"[warn] attach_take_profit 失败 {symbol} tp={tp_price}: {e}")
            try:
                return self.ex.create_order(symbol, "take_profit_market", side, amount, None, {"stopPrice": tp_price, "reduceOnly": True})
            except Exception as e2:
                print(f"[error] attach_take_profit 二次失败 {symbol}: {e2}")
                return None

    def close_position(self, symbol: str, amount: float, side: str = "sell") -> Optional[dict]:
        return self.ex.create_order(symbol, "market", side, amount, None, {"reduceOnly": True})

    def cancel_all_orders(self, symbol: str):
        try:
            self.ex.cancel_all_orders(symbol)
        except Exception as e:
            print(f"[warn] cancel_all_orders {symbol}: {e}")

    def recent_trades(self, symbol: str, since: int, limit: int = 50) -> List[dict]:
        try:
            return self.ex.fetch_my_trades(symbol, since=since, limit=limit)
        except Exception:
            return []

    def ip_used_weight(self) -> tuple:
        """从最近一次响应头读取 IP 累计已用权重（含同 IP 其他脚本），返回 (used, window_sec)。"""
        h = getattr(self.ex, "last_response_headers", None) or {}
        best = (0, 0)
        for k, v in h.items():
            m = re.match(r"^x-mbx-used-weight-(\d+)([sm])$", str(k), re.I)
            if not m:
                continue
            num, unit = int(m.group(1)), m.group(2).lower()
            window = num if unit == "s" else num * 60
            try:
                used = int(v)
            except (TypeError, ValueError):
                continue
            if used >= best[0]:
                best = (used, window)
        return best

    def check(self, symbols: List[str]) -> bool:
        """自检：行情连通性、账户余额、各标的可交易性与最小名义金额。返回是否全部通过。"""
        ok = True
        print(f"[check] exchange={self.cfg.exchange} testnet={self.cfg.testnet} dry_run={self.cfg.dry_run}")
        try:
            t = self.ex.fetch_time()
            print(f"[check] 行情接口连通，交易所时间 {t}")
        except Exception as e:
            print(f"[check] 行情接口不可用: {type(e).__name__}: {e}")
            return False

        try:
            self.load_markets()
            for s in symbols:
                try:
                    m = self.market(s)
                    price = self.fetch_price(s)
                    print(f"[check] {s}: active={m.get('active')} type={m.get('type')} "
                          f"contractSize={self.contract_size(s)} price={price} "
                          f"minNotional={self.min_notional(s)}")
                except Exception as e:
                    print(f"[check] {s} 不可用: {type(e).__name__}: {e}")
                    ok = False
        except Exception as e:
            print(f"[check] 加载市场失败: {e}")
            return False

        if self.cfg.api_key:
            try:
                eq = self.equity()
                print(f"[check] 账户权益约 {eq} USDT")
                try:
                    bal = self.ex.fetch_balance()
                    print(f"[check] 可用 USDT: {bal.get('free', {}).get('USDT')}")
                except Exception:
                    pass
            except Exception as e:
                print(f"[check] 读取账户失败（key 权限/网络？）: {type(e).__name__}: {e}")
                ok = False
        else:
            print("[check] 未配置 API key：只能拉行情，不能下单（模拟盘 DRY_RUN=1 可以跑）")
        return ok


_last_429_ts = 0.0


def recent_rate_limit(within_sec: float = 120.0) -> bool:
    """最近 within_sec 秒内是否命中过 429，用于主循环自适应降频。"""
    return (time.time() - _last_429_ts) < within_sec


def _rate_limit_wait(e: Exception, attempt: int) -> Optional[float]:
    """命中断言 429/限频时返回应等待秒数，非限频异常返回 None。"""
    global _last_429_ts
    text = f"{type(e).__name__} {e}"
    if not ("429" in text or "RateLimit" in type(e).__name__ or "Too Many Requests" in text):
        return None
    _last_429_ts = time.time()
    m = re.search(r"Retry-After['\"]?\s*[:=]?\s*(\d+)", text, re.IGNORECASE)
    if m:
        return max(float(m.group(1)), 5.0)
    # 币安 429 通常冷却约 1 分钟，长退避比快速重试更安全
    return min(120.0, 30.0 * (attempt + 1))


def retry(fn, times: int = 4, wait: float = 1.0, default=None):
    """重试包装：网络抖动短线重试；命中 429 时长退避，避免升级成封 IP。"""
    last = None
    for i in range(times):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            if i < times - 1:
                rl = _rate_limit_wait(e, i)
                if rl is not None:
                    print(f"[rate-limit] 命中 429，退避 {rl:.0f}s 后重试 ({i+1}/{times}): {type(e).__name__}")
                    time.sleep(rl)
                else:
                    time.sleep(wait * (i + 1))
    print(f"[retry] 最终失败: {type(last).__name__}: {last}")
    return default
