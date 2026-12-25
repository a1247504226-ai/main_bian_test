"""离线回测：用与实盘完全相同的信号逻辑，在历史 1m K 线上逐根回放。

数据来源：Binance 公共镜像 data-api.binance.vision（本机可直连），
拉取 1m K 线，聚合成 15m 用于大级别方向判断。

用法：
  python backtest.py --symbol BTCUSDT --days 7
  python backtest.py --symbol ETHUSDT --days 30 --capital 3000
"""
from __future__ import annotations

import argparse
import csv
import os
import time
from typing import Dict, List, Optional

import requests

from config import Config
from strategy import detect_signal, market_regime

PUBLIC_BASE = "https://data-api.binance.vision"


def fetch_klines(symbol: str, interval: str, start_ms: int, end_ms: int) -> List[List[float]]:
    """分页拉取 K 线，返回 [ts, open, high, low, close, volume]。"""
    out: List[List[float]] = []
    cursor = start_ms
    while cursor < end_ms:
        url = f"{PUBLIC_BASE}/api/v3/klines"
        params = {"symbol": symbol, "interval": interval, "startTime": cursor, "endTime": end_ms, "limit": 1000}
        r = requests.get(url, params=params, timeout=20)
        r.raise_for_status()
        data = r.json()
        if not data:
            break
        for k in data:
            out.append([int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])])
        if len(data) < 1000:
            break
        cursor = int(data[-1][0]) + 1
        time.sleep(0.12)  # 遵守限频
    return out


def resample(klines: List[List[float]], factor: int) -> List[List[float]]:
    """把 1m K 线聚合成 factor 分钟 K 线。"""
    out: List[List[float]] = []
    for i in range(0, len(klines) - factor + 1, factor):
        chunk = klines[i:i + factor]
        out.append([
            chunk[0][0],
            chunk[0][1],
            max(c[2] for c in chunk),
            min(c[3] for c in chunk),
            chunk[-1][4],
            sum(c[5] for c in chunk),
        ])
    return out


class Backtester:
    def __init__(self, cfg: Config, fee_rate: float = 0.0005):
        self.cfg = cfg
        self.fee_rate = fee_rate
        self.trades: List[dict] = []
        self.equity_curve: List[tuple] = []
        self.open: Optional[dict] = None
        self.last_close_ts: int = 0  # 上一笔平仓时间（用于冷却）
        self.realized_pnl: float = 0.0

    def run(self, klines: List[List[float]], trend_klines: List[List[float]], symbol: str):
        cfg = self.cfg
        min_bars = max(cfg.box_lookback, cfg.momo_lookback) + cfg.swing_lookback + 3
        warmup = 200  # 给 15m 聚合留出预热
        for i in range(warmup, len(klines)):
            bar = klines[i]
            ts, o, h, l, c, v = bar
            # 15m 数据切片：只使用已完成的 15m K 线
            trend_slice = [k for k in trend_klines if k[0] + 15 * 60_000 <= ts][-120:]

            # 1) 管理持仓
            if self.open is not None:
                pos = self.open
                r = pos["entry"] - pos["stop"]
                # 先判断止损（保守：同一根 K 线先触及止损）
                if l <= pos["stop"]:
                    self._close(pos, pos["stop"], "stop", ts)
                elif pos.get("trailing") and h >= pos["entry"] + cfg.take_profit_r * r:
                    # 移动止盈：达到目标位后改用跟踪止损（高点回撤 trail_pct）
                    pos["trail_peak"] = max(pos.get("trail_peak", pos["entry"]), h)
                    trail_stop = pos["trail_peak"] * (1 - cfg.trail_pct)
                    pos["stop"] = max(pos["stop"], trail_stop)
                    if l <= pos["stop"]:
                        self._close(pos, pos["stop"], "trail", ts)
                elif not pos.get("trailing") and h >= pos["target"]:
                    if cfg.trail_enabled:
                        pos["trailing"] = True
                        pos["trail_peak"] = h
                        pos["stop"] = max(pos["stop"], pos["entry"])
                    else:
                        self._close(pos, pos["target"], "target", ts)
                # 移动止损：达到 trail_after_r 后，止损上移到 entry + 0.5R
                if self.open is not None and not pos.get("trailing"):
                    if h >= pos["entry"] + cfg.trail_after_r * r:
                        pos["stop"] = max(pos["stop"], pos["entry"] + 0.5 * r)

            # 2) 找信号（仅在空仓且满足冷却时）
            if self.open is None and ts - self.last_close_ts >= cfg.cooldown_sec * 1000:
                window = klines[max(0, i - 300):i + 1]
                if len(window) < min_bars:
                    continue
                sig = detect_signal(cfg, symbol, window, trend_slice, ts=ts)
                if sig is not None:
                    self._open(sig, c, ts)

            self.equity_curve.append((ts, self._equity(c)))

    def _open(self, sig, price: float, ts: int):
        margin = self.cfg.position_size if self.cfg.position_size > 0 else self.cfg.total_capital / 3.0
        qty = margin * self.cfg.leverage / price  # 币数（回测简化：合约面值按 1 计）
        risk = (price - sig.stop) * qty
        if risk > self.cfg.total_capital * self.cfg.max_risk_per_trade:
            return
        self.open = {"symbol": sig.symbol, "entry": price, "stop": sig.stop, "target": sig.target,
                     "qty": qty, "opened_at": ts, "reason": sig.reason,
                     "pattern": getattr(sig, "pattern", "box_breakout")}

    def _close(self, pos: dict, price: float, why: str, ts: int):
        qty = pos["qty"]
        pnl = (price - pos["entry"]) * qty
        fee = (price + pos["entry"]) * qty * self.fee_rate
        net = pnl - fee
        self.realized_pnl += net
        self.trades.append({
            "symbol": pos["symbol"], "pattern": pos.get("pattern", ""),
            "entry": pos["entry"], "exit": price, "qty": qty,
            "pnl": net, "pnl_pct": (price - pos["entry"]) / pos["entry"], "why": why,
            "opened_at": pos["opened_at"], "closed_at": ts, "reason": pos["reason"],
        })
        self.open = None
        self.last_close_ts = ts

    def _equity(self, price: float) -> float:
        eq = self.cfg.total_capital + self.realized_pnl
        if self.open is not None:
            eq += (price - self.open["entry"]) * self.open["qty"]
        return eq

    def stats(self) -> Dict[str, float]:
        n = len(self.trades)
        if n == 0:
            return {"trades": 0}
        wins = [t for t in self.trades if t["pnl"] > 0]
        losses = [t for t in self.trades if t["pnl"] <= 0]
        gross_win = sum(t["pnl"] for t in wins)
        gross_loss = -sum(t["pnl"] for t in losses)
        # 最大回撤
        peak = self.cfg.total_capital
        mdd = 0.0
        for _, eq in self.equity_curve:
            peak = max(peak, eq)
            mdd = max(mdd, (peak - eq) / peak if peak > 0 else 0)
        avg_win = gross_win / len(wins) if wins else 0
        avg_loss = gross_loss / len(losses) if losses else 0
        return {
            "trades": n,
            "win_rate": len(wins) / n,
            "pnl": sum(t["pnl"] for t in self.trades),
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "payoff": (avg_win / avg_loss) if avg_loss else float("inf"),
            "profit_factor": (gross_win / gross_loss) if gross_loss else float("inf"),
            "max_drawdown": mdd,
            "final_equity": self.equity_curve[-1][1] if self.equity_curve else self.cfg.total_capital,
        }


def main():
    p = argparse.ArgumentParser(description="Bit浪浪策略离线回测")
    p.add_argument("--symbol", default="BTCUSDT", help="Binance 交易对，如 BTCUSDT")
    p.add_argument("--days", type=int, default=7, help="回测天数（1m 数据，最多约 60 天）")
    p.add_argument("--capital", type=float, default=3000.0)
    p.add_argument("--leverage", type=float, default=5.0)
    p.add_argument("--tp-r", type=float, default=0.0, help="第一目标 R 倍数（0=用默认 2.0）")
    p.add_argument("--trail", type=int, default=None, choices=[0, 1], help="1=移动止盈 0=固定止盈")
    p.add_argument("--cooldown", type=int, default=None, help="平仓后冷却秒数（默认 300）")
    p.add_argument("--pattern", default="", help="形态：box_breakout / momentum_launch / 逗号组合")
    p.add_argument("--out", default="", help="导出逐笔成交 CSV 路径")
    args = p.parse_args()

    end_ms = int(time.time() * 1000)
    start_ms = end_ms - args.days * 24 * 3600 * 1000

    print(f"[backtest] 拉取 {args.symbol} 1m K 线 {args.days} 天 ...")
    klines = fetch_klines(args.symbol, "1m", start_ms, end_ms)
    print(f"[backtest] 共 {len(klines)} 根 1m K 线")
    if not klines:
        raise SystemExit("没有拉到数据，检查网络或交易对")
    trend = resample(klines, 15)

    cfg = Config()
    cfg.total_capital = args.capital
    cfg.leverage = args.leverage
    cfg.only_long = True
    if args.tp_r:
        cfg.take_profit_r = args.tp_r
    if args.trail is not None:
        cfg.trail_enabled = args.trail
    if args.cooldown is not None:
        cfg.cooldown_sec = args.cooldown
    if args.pattern:
        cfg.patterns = args.pattern
    bt = Backtester(cfg)
    bt.run(klines, trend, args.symbol)
    st = bt.stats()
    print("\n===== 回测结果 =====")
    if st.get("trades", 0) == 0:
        print("没有产生任何交易（可能行情未触发条件）")
    else:
        print(f"交易笔数: {st['trades']}")
        print(f"胜率: {st['win_rate']:.2%}")
        print(f"净盈亏: {st['pnl']:+.2f} U  (初始 {args.capital:.0f} U -> 期末 {st['final_equity']:.2f} U)")
        print(f"平均盈利: {st['avg_win']:.2f} U / 平均亏损: {st['avg_loss']:.2f} U")
        print(f"盈亏比: {st['payoff']:.2f} / 利润因子: {st['profit_factor']:.2f}")
        print(f"最大回撤: {st['max_drawdown']:.2%}")
        by_pat: Dict[str, int] = {}
        for t in bt.trades:
            by_pat[t.get("pattern", "")] = by_pat.get(t.get("pattern", ""), 0) + 1
        if len(by_pat) > 1:
            print(f"形态分布: {by_pat}")
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["symbol", "pattern", "entry", "exit", "qty", "pnl", "pnl_pct", "why", "opened_at", "closed_at", "reason"])
            w.writeheader()
            for t in bt.trades:
                w.writerow(t)
        print(f"逐笔成交已导出: {args.out}")
        eq_path = os.path.splitext(args.out)[0] + "_equity.csv"
        with open(eq_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["ts", "equity"])
            w.writerows(bt.equity_curve)
        print(f"资金曲线已导出: {eq_path}")


if __name__ == "__main__":
    main()
