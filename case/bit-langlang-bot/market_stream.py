"""WebSocket 行情流：订阅 K 线和实时价格，不消耗 REST 请求权重。

币安 USDⓈ-M WebSocket 行情流不占 REQUEST_WEIGHT，适合多脚本共用 IP 的场景。
启动时对每个 (symbol, timeframe) 用 REST 拉一次历史初始化，之后完全靠 WS 增量维护；
断线自动重连并重拉历史补齐。若 WS 不可用（如本机网络屏蔽），自动降级到 REST 模式，
由 bot.py 的 K 线收盘对齐 + 缓存兜底，不影响运行。

端点说明：币安同时存在 fstream.binance.com 与 fstream.binancefuture.com 两个合约行情域名，
且路径有 /stream 与 /public/stream 两代。部分 VPS 上旧域名/@kline_* 订阅确认但零推送，
因此默认优先使用 fstream.binancefuture.com，并带多端点自动探测与切换。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Dict, List, Optional

import websocket

from config import Config
from exchange import ExchangeClient, retry

# 主网候选端点（按优先级）：用户实测 fstream.binancefuture.com 的 kline/markPrice 正常推送
MAIN_ENDPOINTS = [
    "wss://fstream.binancefuture.com",
    "wss://fstream.binance.com/public",
    "wss://fstream.binance.com",
]
TESTNET_ENDPOINTS = [
    "wss://testnet.binancefuture.com",
]
# 连接后多少秒内没收到 K 线推送即判定该端点"订阅成功但零推送"，切换下一个
NO_KLINE_TIMEOUT = 12.0


def to_stream_symbol(symbol: str) -> str:
    """'BTC/USDT:USDT' -> 'btcusdt'"""
    return symbol.split(":")[0].replace("/", "").lower()


def to_stream_tf(tf: str) -> str:
    return tf.lower()


class MarketStream:
    def __init__(self, cfg: Config, client: ExchangeClient):
        self.cfg = cfg
        self.client = client
        self.timeframes = sorted({
            cfg.signal_tf,
            cfg.trend_tf,
            {1440: "1d", 240: "4h", 60: "1h"}.get(cfg.htf, f"{cfg.htf}m") if cfg.htf > 0 else cfg.trend_tf,
        })
        self.limit = 200
        self.bars: Dict[tuple, List[List[float]]] = {}
        self.prices: Dict[str, float] = {}
        self.connected = False
        self.last_msg_ts = 0.0
        self.last_kline_ts = 0.0
        self.reconnects = 0
        self.endpoint_idx = 0
        self.active_endpoint = ""
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None

    # ---------- 生命周期 ----------
    def start(self) -> None:
        if not self.cfg.use_ws:
            return
        self._init_history()
        self._thread = threading.Thread(target=self._run, name="market-stream", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def _init_history(self) -> None:
        """启动时 REST 拉一次历史（仅一次），后续靠 WS 增量维护。"""
        for symbol in self.cfg.symbols:
            for tf in self.timeframes:
                data = retry(lambda s=symbol, t=tf: self.client.fetch_ohlcv(s, t, self.limit))
                if data:
                    with self._lock:
                        self.bars[(symbol, tf)] = [list(k) for k in data[-self.limit:]]
            try:
                p = self.client.fetch_price(symbol)
                if p:
                    with self._lock:
                        self.prices[symbol] = float(p)
            except Exception:  # noqa: BLE001
                pass
        print(f"[ws] 历史初始化完成: {len(self.bars)} 个 K 线序列")

    # ---------- 订阅地址 ----------
    def _endpoints(self) -> List[str]:
        if self.cfg.ws_base_url:
            return [self.cfg.ws_base_url.rstrip("/")]
        return TESTNET_ENDPOINTS if self.cfg.testnet else MAIN_ENDPOINTS

    def _streams(self) -> str:
        streams = []
        for symbol in self.cfg.symbols:
            s = to_stream_symbol(symbol)
            for tf in self.timeframes:
                streams.append(f"{s}@kline_{to_stream_tf(tf)}")
            streams.append(f"{s}@markPrice@1s")
        return "/".join(streams)

    def _url(self, base: str) -> str:
        # 若 base 已含 /stream 或 /public，不再重复拼接
        if "/stream" in base:
            return f"{base}?streams={self._streams()}"
        return f"{base}/stream?streams={self._streams()}"

    # ---------- 数据读取（bot 调用）----------
    def get_ohlcv(self, symbol: str, tf: str) -> Optional[List[List[float]]]:
        """取已收盘 K 线；WS 未就绪时返回 None 让 bot 回退 REST。"""
        if not self.connected or time.time() - self.last_msg_ts > 30 or time.time() - self.last_kline_ts > 120:
            return None
        with self._lock:
            data = self.bars.get((symbol, tf))
            if not data:
                return None
            now_ms = int(time.time() * 1000)
            tf_min = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}.get(tf, 1)
            closed_bar = (now_ms // (tf_min * 60_000)) * (tf_min * 60_000) - tf_min * 60_000
            out = [list(k) for k in data if k[0] <= closed_bar]
            return out or None

    def get_price(self, symbol: str) -> Optional[float]:
        if not self.connected or time.time() - self.last_msg_ts > 30:
            return None
        with self._lock:
            return self.prices.get(symbol)

    # ---------- 后台线程 ----------
    def _run(self) -> None:
        eps = self._endpoints()
        while not self._stop.is_set():
            base = eps[self.endpoint_idx % len(eps)]
            url = self._url(base)
            ws = None
            try:
                ws = websocket.create_connection(url, timeout=15, suppress_origin=True, ping_interval=30)
                ws.settimeout(2.0)
                self.connected = True
                self.last_msg_ts = time.time()
                self.active_endpoint = base
                print(f"[ws] 已连接 {base} (订阅 {len(self.timeframes) * len(self.cfg.symbols) + len(self.cfg.symbols)} 个流)")
                connected_at = time.time()
                while not self._stop.is_set():
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        now = time.time()
                        # 订阅确认但零推送：切换端点（例如旧域名只推 @trade）
                        if self.last_kline_ts == 0 and now - connected_at > NO_KLINE_TIMEOUT:
                            raise RuntimeError(f"端点 {base} 无 K 线推送，切换下一个端点")
                        if now - self.last_msg_ts > 30:
                            raise RuntimeError("超过 30 秒无消息")
                        continue
                    if raw:
                        self._on_message(raw)
            except Exception as e:  # noqa: BLE001
                self.connected = False
                self.reconnects += 1
                print(f"[ws] 异常({type(e).__name__})，切换端点/重连: {str(e)[:120]}")
                self.endpoint_idx = (self.endpoint_idx + 1) % len(eps)
                self._stop.wait(2.0)
                if not self._stop.is_set():
                    self._init_history()
            finally:
                self.connected = False
                try:
                    if ws:
                        ws.close()
                except Exception:  # noqa: BLE001
                    pass

    # ---------- 消息解析 ----------
    def _on_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except (ValueError, TypeError):
            return
        data = msg.get("data", msg) if isinstance(msg, dict) else msg
        items = data if isinstance(data, list) else [data]
        with self._lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                self._on_event(item)

    def _on_event(self, data: dict) -> None:
        evt = data.get("e")
        self.last_msg_ts = time.time()
        if evt == "kline":
            k = data.get("k", {})
            sym = data.get("s", "").upper()
            tf = k.get("i")
            for s in self.cfg.symbols:
                if to_stream_symbol(s).upper() == sym:
                    bar = [float(k["t"]), float(k["o"]), float(k["h"]),
                           float(k["l"]), float(k["c"]), float(k["v"])]
                    arr = self.bars.setdefault((s, tf), [])
                    if arr and arr[-1][0] == bar[0]:
                        arr[-1] = bar
                    elif not arr or bar[0] > arr[-1][0]:
                        arr.append(bar)
                        if len(arr) > self.limit:
                            del arr[:-self.limit]
                    self.prices[s] = bar[4]
                    self.last_kline_ts = time.time()
                    break
        elif evt in ("markPriceUpdate", "24hrTicker", "bookTicker"):
            sym = data.get("s", "").upper()
            key = "p" if evt == "markPriceUpdate" else ("c" if evt == "24hrTicker" else "b")
            try:
                price = float(data[key])
            except (KeyError, TypeError, ValueError):
                return
            for s in self.cfg.symbols:
                if to_stream_symbol(s).upper() == sym:
                    self.prices[s] = price
                    break
