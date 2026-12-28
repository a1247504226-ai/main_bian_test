"""信号层：只用 OHLCV 数据计算市场阶段、箱体突破/主升浪启动与 5 分钟拐点止损。

不依赖任何外部指标库，回测与实盘共用同一套逻辑。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from config import Config


@dataclass
class Signal:
    symbol: str
    side: str                 # long / short
    entry: float              # 参考入场价（信号 K 线收盘价）
    stop: float               # 止损价
    target: float             # 第一目标价
    reason: str               # 触发原因（写日志用）
    pattern: str = "box_breakout"
    ts: int = 0               # 信号时间戳 ms


def _ema(values: List[float], period: int) -> List[float]:
    out: List[float] = []
    k = 2.0 / (period + 1)
    for i, v in enumerate(values):
        out.append(v if i == 0 else v * k + out[-1] * (1 - k))
    return out


def market_regime(closes: List[float]) -> str:
    """市场四季（简化版）：用大级别 EMA20/EMA60 判断。

    summer：短均线在长均线上方且向上（主升浪，积极做）
    spring：短均线在长均线上方但走平（转暖，小仓试）
    autumn：短均线刚跌破长均线（转冷，降低频率）
    winter：短均线明显在长均线下方（休息，不开仓）
    """
    if len(closes) < 60:
        return "spring"
    e20 = _ema(closes, 20)
    e60 = _ema(closes, 60)
    if e20[-1] > e60[-1] and e20[-1] > e20[-6]:
        return "summer"
    if e20[-1] > e60[-1]:
        return "spring"
    if e20[-1] > e60[-1] * 0.995:
        return "autumn"
    return "winter"


def find_box(highs: List[float], lows: List[float], lookback: int) -> Optional[tuple]:
    """返回最近 lookback 根 K 线（不含最后一根信号 K）的箱体 (box_high, box_low, box_range)。"""
    if len(highs) < lookback + 2:
        return None
    box_high = max(highs[-lookback - 1:-1])
    box_low = min(lows[-lookback - 1:-1])
    if box_low <= 0:
        return None
    return box_high, box_low, (box_high - box_low) / box_low


def swing_low(lows: List[float], lookback: int) -> float:
    """最近 lookback 根（不含最后一根）的最低点，作为多头止损参考。"""
    return min(lows[-lookback - 1:-1])


def swing_high(highs: List[float], lookback: int) -> float:
    """最近 lookback 根（不含最后一根）的最高点，作为空头止损参考。"""
    return max(highs[-lookback - 1:-1])


def _build_signal(cfg: Config, symbol: str, lows: List[float], entry: float,
                  pattern: str, reason: str, ts: int) -> Optional[Signal]:
    """公共尾部：算 5 分钟拐点止损、校验止损幅度、算 R 倍数目标。"""
    stop = swing_low(lows, cfg.swing_lookback) * (1 - cfg.stop_buffer)
    if stop >= entry:
        return None
    stop_pct = (entry - stop) / entry
    if stop_pct <= 0 or stop_pct > cfg.max_stop_pct:
        return None
    target = entry + cfg.take_profit_r * (entry - stop)
    return Signal(symbol=symbol, side="long", entry=entry, stop=stop, target=target,
                  reason=reason, pattern=pattern, ts=ts)


def detect_box_breakout(cfg: Config, symbol: str, highs: List[float], lows: List[float],
                        closes: List[float], vols: List[float], ts: int) -> Optional[Signal]:
    """形态一：箱体压缩后的向上突破（盘整越久、振幅越窄，突破越有效）。"""
    box = find_box(highs, lows, cfg.box_lookback)
    if box is None:
        return None
    box_high, box_low, box_range = box
    if box_range > cfg.box_max_range:
        return None

    entry = closes[-1]
    prev_vol = sum(vols[-cfg.box_lookback - 1:-1]) / cfg.box_lookback
    if prev_vol <= 0:
        return None
    breakout = entry > box_high * (1 + cfg.breakout_buffer) and highs[-1] > box_high
    volume_ok = vols[-1] >= prev_vol * cfg.vol_mult
    if not (breakout and volume_ok):
        return None

    reason = (f"box_breakout box_high={box_high:.6g} range={box_range:.2%} "
              f"vol_x={vols[-1] / prev_vol:.2f}")
    return _build_signal(cfg, symbol, lows, entry, "box_breakout", reason, ts)


def detect_momentum_launch(cfg: Config, symbol: str, highs: List[float], lows: List[float],
                           closes: List[float], vols: List[float], ts: int) -> Optional[Signal]:
    """形态二：主升浪启动（均线多头排列 + 放量突破近期高点 + 近 N 根已有涨幅）。

    与箱体突破互补：箱体突破要求“压缩后突破”，主升浪要求“已经在走强、加速”。
    """
    if len(closes) < 70:
        return None
    e20 = _ema(closes, 20)
    e60 = _ema(closes, 60)
    # 均线多头排列：EMA20 在 EMA60 上方且向上
    if not (e20[-1] > e60[-1] and e20[-1] > e20[-4]):
        return None

    n = cfg.momo_lookback
    if len(closes) < n + 2:
        return None
    recent_high = max(highs[-n - 1:-1])           # 前 n 根的高点（不含信号 K）
    entry = closes[-1]
    if entry <= recent_high * (1 + cfg.breakout_buffer):
        return None

    # 近 n 根涨幅（启动特征）
    base = closes[-n - 1]
    if base <= 0:
        return None
    gain = (entry - base) / base
    if gain < cfg.momo_min_gain:
        return None

    prev_vol = sum(vols[-n - 1:-1]) / n
    if prev_vol <= 0 or vols[-1] < prev_vol * cfg.vol_mult:
        return None

    # 不能离 EMA20 太远（避免追高）
    ext = (entry - e20[-1]) / e20[-1]
    if ext > cfg.momo_max_extension:
        return None

    reason = (f"momentum_launch high={recent_high:.6g} gain_{n}={gain:.2%} "
              f"vol_x={vols[-1] / prev_vol:.2f} ext={ext:.2%}")
    return _build_signal(cfg, symbol, lows, entry, "momentum_launch", reason, ts)


def htf_bullish(cfg: Config, htf_closes: Optional[List[float]]) -> bool:
    """大级别过滤：HTF（如日线）EMA20 > EMA60 且 EMA20 向上。cfg.htf=0 时直接放行。"""
    if cfg.htf <= 0:
        return True
    if not htf_closes or len(htf_closes) < 61:
        return False
    e20 = _ema(htf_closes, 20)
    e60 = _ema(htf_closes, 60)
    return bool(e20[-1] > e60[-1] and e20[-1] > e20[-2])


def htf_bearish(cfg: Config, htf_closes: Optional[List[float]]) -> bool:
    """大级别空头：HTF（日线）EMA20 < EMA60 且 EMA20 向下。cfg.htf=0 时直接放行。"""
    if cfg.htf <= 0:
        return True
    if not htf_closes or len(htf_closes) < 61:
        return False
    e20 = _ema(htf_closes, 20)
    e60 = _ema(htf_closes, 60)
    return bool(e20[-1] < e60[-1] and e20[-1] < e20[-2])


def detect_short_signal(
    cfg: Config,
    symbol: str,
    ohlcv: List[List[float]],
    trend_ohlcv: Optional[List[List[float]]] = None,
    ts: int = 0,
    drop_last: bool = False,
    htf_closes: Optional[List[float]] = None,
) -> Optional[Signal]:
    """反弹做空（仅用于减半后 18~30 月熊市窗口）：前 6 根内曾站上 EMA20，当前收盘跌破 EMA20，
    均线空头排列、放量、日线空头趋势、非冬季。"""
    if drop_last:
        ohlcv = ohlcv[:-1]
    if len(ohlcv) < 70:
        return None
    highs = [c[2] for c in ohlcv]
    lows = [c[3] for c in ohlcv]
    closes = [c[4] for c in ohlcv]
    vols = [c[5] for c in ohlcv]
    e20 = _ema(closes, 20)
    e60 = _ema(closes, 60)

    if trend_ohlcv and len(trend_ohlcv) >= 60:
        regime = market_regime([c[4] for c in trend_ohlcv])
    else:
        regime = market_regime(closes)
    level = {"winter": 0, "autumn": 1, "spring": 2, "summer": 3}.get(regime, 2)
    if level < cfg.min_regime + 1:
        return None
    if not htf_bearish(cfg, htf_closes):
        return None
    if not (closes[-1] < e20[-1] and e20[-1] < e60[-1]):
        return None
    recent_above = any(closes[-k] > e20[-k] for k in range(2, 8))  # 前 6 根内曾站上 EMA20
    if not recent_above:
        return None
    vol_avg = sum(vols[-21:-1]) / 20.0
    if vol_avg <= 0 or vols[-1] < vol_avg * cfg.vol_mult:
        return None
    stop = swing_high(highs, cfg.swing_lookback) * (1 + cfg.stop_buffer)
    entry = closes[-1]
    if stop <= entry:
        return None
    stop_pct = (stop - entry) / entry
    if stop_pct <= 0 or stop_pct > cfg.max_stop_pct:
        return None
    target = entry - cfg.take_profit_r * (stop - entry)
    return Signal(symbol=symbol, side="short", entry=entry, stop=stop, target=target,
                  reason=f"short_bounce stop_pct={stop_pct:.2%} regime={regime}",
                  pattern="short_bounce", ts=ts)


def detect_signal(
    cfg: Config,
    symbol: str,
    ohlcv: List[List[float]],
    trend_ohlcv: Optional[List[List[float]]] = None,
    ts: int = 0,
    drop_last: bool = False,
    htf_closes: Optional[List[float]] = None,
) -> Optional[Signal]:
    """检测信号。

    ohlcv: 小级别 K 线，元素 [ts, open, high, low, close, volume]
    trend_ohlcv: 大级别 K 线，用来判断市场阶段
    drop_last: True 表示最后一根 K 线尚未收盘（实盘轮询时用），先剔除再判断，
               避免同一根未收盘 K 线反复触发信号；回测逐根回放时传 False。
    htf_closes: 更大级别（日线）的收盘价序列，用于 HTF 过滤（cfg.htf > 0 时必传）
    """
    if drop_last:
        ohlcv = ohlcv[:-1]
    min_bars = max(cfg.box_lookback, cfg.momo_lookback) + cfg.swing_lookback + 3
    if len(ohlcv) < min_bars:
        return None

    highs = [c[2] for c in ohlcv]
    lows = [c[3] for c in ohlcv]
    closes = [c[4] for c in ohlcv]
    vols = [c[5] for c in ohlcv]

    # 1) 大级别阶段过滤：低于 min_regime 的阶段不开新仓（默认只过滤冬季）
    if trend_ohlcv and len(trend_ohlcv) >= 60:
        regime = market_regime([c[4] for c in trend_ohlcv])
    else:
        regime = market_regime(closes)
    level = {"winter": 0, "autumn": 1, "spring": 2, "summer": 3}.get(regime, 2)
    if level < cfg.min_regime + 1:
        return None

    # 1.5) 大级别过滤（HTF，日线 EMA20>EMA60 且向上）
    if not htf_bullish(cfg, htf_closes):
        return None

    # 2) 按配置选择形态（按顺序尝试，命中即返回）
    patterns = [p.strip() for p in cfg.patterns.split(",") if p.strip()]
    for p in patterns:
        sig = None
        if p == "box_breakout":
            sig = detect_box_breakout(cfg, symbol, highs, lows, closes, vols, ts)
        elif p == "momentum_launch":
            sig = detect_momentum_launch(cfg, symbol, highs, lows, closes, vols, ts)
        if sig is not None:
            sig.reason = f"{sig.reason} regime={regime}"
            return sig
    return None
