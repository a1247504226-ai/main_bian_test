#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查询币安 U 本位（USDT 计价）币对价格，并输出近 1 小时 / 15 分钟高低点。

仅使用 Python 标准库，Windows cmd 直接运行：
    python binance_price.py                 # 默认 BTCUSDT
    python binance_price.py ETH             # 指定币对
    python binance_price.py SOLUSDT         # 指定完整交易对
    python binance_price.py ETH --futures   # 强制使用 U 本位合约接口
    python binance_price.py BTC --spot      # 强制使用现货接口
    python binance_price.py BTC --json      # 输出 JSON，便于二次处理

说明：默认 auto 模式优先访问币安 U 本位合约接口 (fapi.binance.com)，
若当前网络不可达则自动降级到币安官方现货公共行情镜像 (data-api.binance.vision)，
并在输出中明确标注实际数据源，避免混淆合约价与现货价。
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))

FUTURES_ENDPOINTS = [
    ("币安 U 本位合约", "https://fapi.binance.com", "/fapi/v1"),
    ("币安 U 本位合约(备用1)", "https://fapi1.binance.com", "/fapi/v1"),
    ("币安 U 本位合约(备用2)", "https://fapi2.binance.com", "/fapi/v1"),
]
SPOT_ENDPOINTS = [
    ("币安现货公共行情镜像", "https://data-api.binance.vision", "/api/v3"),
    ("币安现货", "https://api.binance.com", "/api/v3"),
]

QUOTE_ASSETS = ("USDT", "USDC", "FDUSD", "TUSD", "BUSD", "USDP", "BTC", "ETH", "TRY")


def normalize_symbol(raw):
    """规范化交易对：BTC / btc/usdt / BTC-USDT -> BTCUSDT"""
    s = "".join(ch for ch in raw.upper() if ch.isalnum())
    if not s:
        raise ValueError("交易对不能为空")
    if any(s.endswith(q) and len(s) > len(q) for q in QUOTE_ASSETS):
        return s
    return s + "USDT"


def http_get_json(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_error_message(exc):
    if isinstance(exc, urllib.error.HTTPError):
        try:
            body = json.loads(exc.read().decode("utf-8"))
            return "HTTP %s: %s (code %s)" % (exc.code, body.get("msg", ""), body.get("code", ""))
        except Exception:
            return "HTTP %s" % exc.code
    if isinstance(exc, urllib.error.URLError):
        return "网络不可达/超时: %s" % exc.reason
    return str(exc)


def pick_source(mode):
    """按模式挑选可用的行情源，返回 (名称, 根域名, 路径前缀, 尝试错误列表)"""
    if mode == "spot":
        candidates = [(*s, 4) for s in SPOT_ENDPOINTS]
    elif mode == "futures":
        candidates = [(*s, 3) for s in FUTURES_ENDPOINTS]
    else:
        # auto：合约只快速试探一次，失败即切现货镜像，避免长时间等待
        candidates = [(*FUTURES_ENDPOINTS[0], 1.2), (*SPOT_ENDPOINTS[0], 4)]

    errors = []
    for name, base, prefix, timeout in candidates:
        try:
            http_get_json(base + prefix + "/ticker/price?symbol=BTCUSDT", timeout)
            return name, base, prefix, errors
        except Exception as exc:
            errors.append("%s: %s" % (name, api_error_message(exc)))
    return None, None, None, errors


def fetch_all(symbol, source, timeout=8):
    name, base, prefix = source
    url = base + prefix
    ticker = http_get_json(url + "/ticker/24hr?symbol=" + symbol, timeout)
    klines_1m = http_get_json(url + "/klines?symbol=" + symbol + "&interval=1m&limit=60", timeout)
    kline_1h = http_get_json(url + "/klines?symbol=" + symbol + "&interval=1h&limit=1", timeout)
    kline_15m = http_get_json(url + "/klines?symbol=" + symbol + "&interval=15m&limit=1", timeout)
    return {
        "source": name,
        "ticker": ticker,
        "klines_1m": klines_1m,
        "kline_1h": kline_1h[0],
        "kline_15m": kline_15m[0],
    }


def fmt_price(value):
    v = float(value)
    if v >= 1000:
        return "{:,.2f}".format(v)
    if v >= 1:
        return "{:,.4f}".format(v)
    if v >= 0.01:
        return "{:,.6f}".format(v)
    return "{:,.8f}".format(v)


def fmt_time(ms):
    return datetime.fromtimestamp(ms / 1000, tz=BJ_TZ).strftime("%Y-%m-%d %H:%M")


def fmt_hm(ms):
    return datetime.fromtimestamp(ms / 1000, tz=BJ_TZ).strftime("%H:%M")


def window_stats(klines):
    """从一组 1m K 线中找出最高/最低价及对应时间"""
    hi = max(klines, key=lambda k: float(k[3]))
    lo = min(klines, key=lambda k: float(k[4]))
    return {
        "high": float(hi[3]),
        "high_time": int(hi[0]),
        "low": float(lo[4]),
        "low_time": int(lo[0]),
        "amplitude_pct": (float(hi[3]) - float(lo[4])) / float(lo[4]) * 100 if float(lo[4]) else 0.0,
    }


def candle_info(k):
    return {
        "open": float(k[1]),
        "high": float(k[2]),
        "low": float(k[3]),
        "close": float(k[4]),
        "open_time": int(k[0]),
        "close_time": int(k[6]),
    }


def build_result(symbol, raw):
    t = raw["ticker"]
    k1m = raw["klines_1m"]
    price = float(t["lastPrice"])
    change_pct = float(t["priceChangePercent"])
    change = float(t["priceChange"])
    stats_1h = window_stats(k1m)
    stats_15m = window_stats(k1m[-15:])
    c_1h = candle_info(raw["kline_1h"])
    c_15m = candle_info(raw["kline_15m"])
    return {
        "symbol": symbol,
        "source": raw["source"],
        "update_time": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S") + " (北京时间)",
        "price": price,
        "change_24h": change,
        "change_pct_24h": change_pct,
        "high_24h": float(t["highPrice"]),
        "low_24h": float(t["lowPrice"]),
        "window_1h": stats_1h,
        "window_15m": stats_15m,
        "candle_1h": c_1h,
        "candle_15m": c_15m,
        "dist_from_1h_high_pct": (price - stats_1h["high"]) / stats_1h["high"] * 100,
        "dist_from_1h_low_pct": (price - stats_1h["low"]) / stats_1h["low"] * 100,
    }


def render_text(r, notice=None):
    line = "=" * 66
    sub = "-" * 66
    quote = "USDT" if r["symbol"].endswith("USDT") else r["symbol"][-4:]
    sign = "+" if r["change_pct_24h"] >= 0 else ""
    change_text = ("{:+,.2f}" if r["price"] >= 1000 else "{:+,.4f}").format(r["change_24h"])
    market_tag = "U 本位合约" if "合约" in r["source"] else "现货"
    out = [
        line,
        " 币安行情 | %s  (%s / %s 计价)" % (r["symbol"], market_tag, quote),
        " 数据源  : %s" % r["source"],
        " 更新时间: %s" % r["update_time"],
        sub,
        " 最新价格: %s %s" % (fmt_price(r["price"]), quote),
        " 24h 涨跌: %s%s%% (%s)   24h 高/低: %s / %s"
        % (sign, r["change_pct_24h"], change_text,
           fmt_price(r["high_24h"]), fmt_price(r["low_24h"])),
        sub,
        " 【滚动窗口高低点】基于最近 60 根 1 分钟 K 线",
        " 近 1 小时 : 高 %s (%s)   低 %s (%s)   振幅 %.2f%%"
        % (fmt_price(r["window_1h"]["high"]), fmt_hm(r["window_1h"]["high_time"]),
           fmt_price(r["window_1h"]["low"]), fmt_hm(r["window_1h"]["low_time"]),
           r["window_1h"]["amplitude_pct"]),
        " 近 15 分钟: 高 %s (%s)   低 %s (%s)   振幅 %.2f%%"
        % (fmt_price(r["window_15m"]["high"]), fmt_hm(r["window_15m"]["high_time"]),
           fmt_price(r["window_15m"]["low"]), fmt_hm(r["window_15m"]["low_time"]),
           r["window_15m"]["amplitude_pct"]),
        sub,
        " 【当前 K 线高低点】未收盘，随行情实时变动",
        " 1 小时 K : 高 %s   低 %s   开盘 %s"
        % (fmt_price(r["candle_1h"]["high"]), fmt_price(r["candle_1h"]["low"]),
           fmt_hm(r["candle_1h"]["open_time"])),
        " 15分 K   : 高 %s   低 %s   开盘 %s"
        % (fmt_price(r["candle_15m"]["high"]), fmt_price(r["candle_15m"]["low"]),
           fmt_hm(r["candle_15m"]["open_time"])),
        sub,
        " 价格位置 : 距 1h 高点 %.2f%%  |  距 1h 低点 %+.2f%%"
        % (r["dist_from_1h_high_pct"], r["dist_from_1h_low_pct"]),
    ]
    if notice:
        out.append(" 提示     : %s" % notice)
    out.append(line)
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description="Binance USDT price & 1h/15m high-low checker")
    parser.add_argument("symbol", nargs="?", default="BTC", help="交易对，默认 BTC（如 ETH、SOLUSDT）")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--futures", action="store_true", help="强制使用 U 本位合约接口")
    group.add_argument("--spot", action="store_true", help="强制使用现货接口")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    parser.add_argument("--timeout", type=float, default=8, help="单次请求超时秒数，默认 8")
    args = parser.parse_args()

    try:
        symbol = normalize_symbol(args.symbol)
    except ValueError as exc:
        print("参数错误: %s" % exc)
        return 2

    mode = "futures" if args.futures else ("spot" if args.spot else "auto")
    name, base, prefix, errors = pick_source(mode)
    source = (name, base, prefix) if name else None
    if source is None:
        print("错误：所有币安行情接口均不可达。")
        for e in errors:
            print("  - %s" % e)
        print("请检查网络或代理设置后重试。")
        return 1

    notice = None
    if mode == "auto" and "合约" not in source[0]:
        notice = "当前网络无法访问 U 本位合约接口，已自动切换为币安现货行情（非合约价）"

    try:
        raw = fetch_all(symbol, source, args.timeout)
    except urllib.error.HTTPError as exc:
        print("查询失败：%s" % api_error_message(exc))
        print("请确认交易对 %s 在币安%s市场存在。" % (symbol, "现货" if "现货" in source[0] else "U 本位合约"))
        return 1
    except Exception as exc:
        print("查询失败：%s" % api_error_message(exc))
        return 1

    result = build_result(symbol, raw)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render_text(result, notice))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消")
        sys.exit(130)
