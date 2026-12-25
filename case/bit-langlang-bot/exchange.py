"""交易所适配层：统一 ccxt 的 binanceusdm / okx 测试网与实盘调用。"""
from __future__ import annotations

import math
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
        name = self.cfg.exchange.lower()
        if name in ("binanceusdm", "binance", "binance_futures"):
            ex = ccxt.binanceusdm(common)
            if self.cfg.testnet:
                # Binance U 本位测试网
                ex.set_sandbox_mode(True)
                ex.urls["api"]["fapiPublic"] = self.cfg.testnet_fapi
                ex.urls["api"]["fapiPublicV2"] = self.cfg.testnet_fapi.replace("/fapi/v1", "/fapi/v2")
                ex.urls["api"]["fapiPublicV3"] = self.cfg.testnet_fapi.replace("/fapi/v1", "/fapi/v3")
            return ex
        if name == "okx":
            ex = ccxt.okx(common)
            if self.cfg.testnet:
                ex.set_sandbox_mode(True)
                if self.cfg.testnet_okx_header:
                    ex.headers["x-simulated-trading"] = "1"
            return ex
        raise SystemExit(f"不支持的交易所: {self.cfg.exchange}")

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

    def amount_for(self, symbol: str, price: float, margin_usdt: float) -> float:
        """按保证金与杠杆计算下单数量（合约张数），并按精度取整。"""
        self.load_markets()
        m = self.market(symbol)
        contract_size = float(m.get("contractSize") or 1.0)
        notional = margin_usdt * self.cfg.leverage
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
        """把价格向下取整到 tick，保证止损价不会高于计算值。"""
        tick = self.stop_price_tick(symbol)
        if tick <= 0:
            return price
        return (int(price / tick)) * tick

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


def retry(fn, times: int = 3, wait: float = 1.0, default=None):
    """简单的重试包装，网络抖动时不至于直接崩。"""
    last = None
    for i in range(times):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            if i < times - 1:
                time.sleep(wait * (i + 1))
    print(f"[retry] 最终失败: {type(last).__name__}: {last}")
    return default
