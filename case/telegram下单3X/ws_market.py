"""币安 U 本位合约 WebSocket 行情缓存（零第三方依赖，零 REST 权重）。

2026-12-26：实测 VPS 上 `fstream.binance.com` 只推 @trade，而
`fstream.binancefuture.com` 完整推送 @markPrice 与 @kline_*。
2026-12-28：流量优化——全市场 !markPrice@arr@1s 实测 122KB/s ≈ 10.8GB/天/进程，
两个 bot 合计 ~21.6GB/天。改为【按需单币订阅】：
  - 标记价 + 资金费率：<sym>@markPrice@1s（0.2KB/s，约 0.02GB/天/币，降 500 倍）
  - 4h K 线：<sym>@kline_<interval>（首次 REST 种子，之后零权重）
  - 只订阅当前关心的币种，长期未访问的流自动 UNSUBSCRIBE，防订阅膨胀。
本模块用标准库 socket + ssl 实现最小 RFC6455 客户端，后台常驻单连接。

设计原则（实盘安全）：
  1. 只提供「带新鲜度校验」的读接口；缓存过期/断线一律返回 None，
     调用方回退 REST，绝不用过时价下单或移损。
  2. 所有网络异常、帧异常在后台线程内消化并限流告警，绝不抛到主流程。
  3. 断线自动重连（指数退避 2~30 秒）并恢复全部订阅；ping/pong 保活。
  4. 环境变量 BINANCE_MARKET_WS=0 可一键关闭，全量回退 REST。
"""
import base64
import json
import logging
import os
import socket
import ssl
import struct
import threading
import time
from typing import Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

WS_MAINNET = "fstream.binancefuture.com"
# 2026-12-31：testnet.binance.vision 是【现货】测试网，不推合约 @markPrice。
# U 本位合约测试网行情流官方域名是 stream.binancefuture.com（/ws 单流、/stream 组合流）。
WS_TESTNET = "stream.binancefuture.com"


class WsMarket:
    """后台 WebSocket 行情缓存；所有读方法都是非阻塞的。"""

    def __init__(self, testnet: bool = False, host: str = ""):
        override = os.environ.get("BINANCE_WS_HOST", "").strip()
        self.host = override or host or (WS_TESTNET if testnet else WS_MAINNET)
        self._stop = threading.Event()
        self._sock = None
        # 持久帧缓冲：一次 recv 可能读到多帧，必须跨次 _read_frame 保留余下字节
        self._buf = bytearray()
        # 2026-12-31：_ensure_stream 持锁调 _send_*，_send_text 失败要就地置空 _sock，
        # 同一线程会二次进锁 → 必须可重入，否则自锁死。
        self._lock = threading.RLock()
        # {symbol: (mark_price, funding_rate, recv_ts)}
        self._mark: Dict[str, Tuple[float, Optional[float], float]] = {}
        # {(symbol, interval): {open_time_ms: (close, is_closed)}}
        self._klines: Dict[Tuple[str, str], Dict[int, Tuple[float, bool]]] = {}
        # 2026-12-31：每个 (币种, 周期) 单独的最后推送时间。
        # 原来用全局 _last_frame 判新鲜度，只要别的流在推，陈旧 K 线也会被当新鲜返回。
        self._kline_at: Dict[Tuple[str, str], float] = {}
        # 已请求的动态订阅流名（重连后恢复）+ 最后访问时间（用于淘汰闲置流）
        self._subs: set = set()
        self._sub_at: Dict[str, float] = {}
        self.MAX_STREAMS = 12
        self.IDLE_UNSUB_SEC = 1800
        self._last_frame = 0.0
        self._last_warn = 0.0
        self._thread = threading.Thread(target=self._run, name="ws-market", daemon=True)

    # ---------------- 对外读接口（非阻塞） ----------------
    def start(self):
        self._thread.start()
        log.info("WebSocket 行情已启动：wss://%s（按需单币 @markPrice@1s / @kline_*）", self.host)

    def stop(self):
        self._stop.set()
        s = self._sock
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def healthy(self, max_age: float = 10.0) -> bool:
        return bool(self._last_frame and time.time() - self._last_frame <= max_age)

    def mark_price(self, symbol: str, max_age: float = 2.5) -> Optional[float]:
        # 按需订阅该币标记价；首帧未到时返回 None，调用方回退 REST（权重 1）
        self._ensure_stream(f"{symbol.lower()}@markPrice@1s")
        hit = self._mark.get(symbol.upper())
        if hit and time.time() - hit[2] <= max_age:
            return hit[0]
        return None

    def funding_rate(self, symbol: str, max_age: float = 15.0) -> Optional[float]:
        self._ensure_stream(f"{symbol.lower()}@markPrice@1s")
        hit = self._mark.get(symbol.upper())
        if hit and hit[1] is not None and time.time() - hit[2] <= max_age:
            return hit[1]
        return None

    def kline_closes(self, symbol: str, interval: str, need: int,
                     max_age: float = 30.0) -> Optional[List[float]]:
        """返回已收盘 K 线的收盘价（按时间升序）；不足或过期返回 None。

        调用即按需订阅 <sym>@kline_<interval>，首次需 REST 种子，
        之后同一币种同周期直接读 WS 缓存，零 REST 权重。
        """
        sym = symbol.upper()
        key = (sym, interval)
        self._ensure_stream(f"{sym.lower()}@kline_{interval}")
        with self._lock:
            bars = self._klines.get(key)
            if not bars:
                return None
            # 2026-12-31：按【本 (币种, 周期)】的最后推送时间判新鲜度，
            # 不再用全局 _last_frame（别的流在推不能证明这条 K 线是新的）。
            if time.time() - self._kline_at.get(key, 0.0) > max_age:
                return None
            closes = [c for _t, (c, closed) in sorted(bars.items()) if closed]
        return closes[-need:] if len(closes) >= need else None

    def _ensure_stream(self, stream: str):
        """按需订阅并刷新访问时间；闲置过久且流数超上限时 UNSUBSCRIBE。"""
        now = time.time()
        with self._lock:
            self._sub_at[stream] = now
            if stream not in self._subs:
                self._subs.add(stream)
                # 2026-12-31：旧版「先登记再发送」且 _send_text 无异常保护，
                # 重连窗口里 sendall 抛错 → 订阅已登记却没发出，直到下次断线
                # 重连才恢复，调用方 try/except 吞异常表现为静默全量回退 REST。
                # 现在：发送失败就地回滚登记，下次读价会重新登记重试。
                if not self._stop.is_set() and not self._send_subscribe([stream]):
                    self._subs.discard(stream)
                    self._sub_at.pop(stream, None)
                    self._warn(f"订阅 {stream} 发送失败，已回滚待重试")
            if len(self._subs) > self.MAX_STREAMS:
                stale = [s for s, t in self._sub_at.items()
                         if s in self._subs and now - t > self.IDLE_UNSUB_SEC]
                stale.sort(key=lambda s: self._sub_at[s])
                drop = stale[:len(self._subs) - self.MAX_STREAMS]
                if drop:
                    for s in drop:
                        self._subs.discard(s)
                        self._sub_at.pop(s, None)
                    if not self._stop.is_set():
                        self._send_unsubscribe(drop)

    def seed_klines(self, symbol: str, interval: str, rows: list):
        """把 REST 拉到的种子 K 线喂进缓存，让后续同币 RSI 零权重。"""
        sym = symbol.upper()
        key = (sym, interval)
        with self._lock:
            bars = self._klines.setdefault(key, {})
            for k in rows:
                try:
                    bars[int(k[0])] = (float(k[4]), True)
                except (TypeError, ValueError, IndexError):
                    continue
            # 只保留最近 64 根，避免长时间运行内存增长
            if len(bars) > 64:
                for t in sorted(bars)[:-64]:
                    del bars[t]
            # REST 种子刚拉到，按本 key 记新鲜度（之后由 WS 帧续期）
            self._kline_at[key] = time.time()

    # ---------------- 内部：连接与帧处理 ----------------
    def _warn(self, msg: str):
        now = time.time()
        if now - self._last_warn >= 30:
            self._last_warn = now
            log.warning("WsMarket: %s", msg)

    def _send_subscribe(self, streams: List[str]) -> bool:
        """返回订阅是否「已落实」：无连接时算已登记（_connect 会恢复），发送失败返回 False。"""
        if not streams:
            return True
        if self._sock is None:
            return True     # 登记在 _subs 里，等 _connect 恢复全部订阅
        return self._send_text(json.dumps(
            {"method": "SUBSCRIBE", "params": streams, "id": int(time.time())}))

    def _send_unsubscribe(self, streams: List[str]) -> bool:
        if not streams or self._sock is None:
            return True
        return self._send_text(json.dumps(
            {"method": "UNSUBSCRIBE", "params": streams, "id": int(time.time())}))

    def _send_text(self, text: str) -> bool:
        """2026-12-31：所有网络写都在后台线程内消化，绝不把异常抛给主流程。"""
        try:
            pl = text.encode("utf-8")
            mask = os.urandom(4)
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(pl))
            n = len(pl)
            hdr = bytes([0x81, 0x80 | (n if n < 126 else 126)])
            if n >= 126:
                hdr += struct.pack("!H", n)
            self._sock.sendall(hdr + mask + masked)
            return True
        except Exception as e:
            # 连接已废：置空让 _ensure_stream 回滚登记、_run 走重连
            with self._lock:
                self._sock = None
            self._warn(f"订阅帧发送失败 {type(e).__name__}: {str(e)[:80]}")
            return False

    def _send_ping(self):
        if self._sock is None:
            return
        mask = os.urandom(4)
        pl = b"hb"
        self._sock.sendall(bytes([0x89, 0x80 | len(pl)]) + mask +
                           bytes(b ^ mask[i % 4] for i, b in enumerate(pl)))

    def _take(self, s, n: int) -> bytes:
        while len(self._buf) < n:
            d = s.recv(262144)
            if not d:
                raise EOFError("socket closed")
            self._buf += d
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_frame(self, s) -> Tuple[int, bytes]:
        b1, b2 = self._take(s, 2)
        op = b1 & 0x0F
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", self._take(s, 2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self._take(s, 8))[0]
        return op, self._take(s, n) if n else b""

    def _connect(self):
        key = base64.b64encode(os.urandom(16)).decode()
        raw = socket.create_connection((self.host, 443), timeout=8)
        s = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        s.settimeout(2.0)
        req = (
            f"GET /ws HTTP/1.1\r\nHost: {self.host}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        s.sendall(req.encode())
        hdr = b""
        while b"\r\n\r\n" not in hdr:
            chunk = s.recv(65536)
            if not chunk:
                raise EOFError("handshake closed")
            hdr += chunk
        head, rest = hdr.split(b"\r\n\r\n", 1)
        if b"101" not in head.split(b"\r\n")[0]:
            raise RuntimeError("WS handshake failed: " + head[:120].decode(errors="replace"))
        self._sock = s
        self._buf = bytearray(rest)
        # 只恢复已按需订阅的流（不再订阅全市场广播，省 ~21GB/天流量）
        streams = sorted(self._subs)
        # 2026-12-31：恢复订阅失败必须重连，不能「连上了但一条流都没订」地空转
        if streams and not self._send_subscribe(streams):
            self._sock = None
            try:
                s.close()
            except Exception:
                pass
            raise RuntimeError("WS 订阅恢复失败，重连")
        # 连接建立即算活跃（空订阅时没有行情帧，但连接本身健康）
        self._last_frame = time.time()
        return s

    def _handle(self, payload: bytes):
        data = json.loads(payload.decode("utf-8"))
        now = time.time()
        self._last_frame = now
        items = data if isinstance(data, list) else [data]
        for d in items:
            if not isinstance(d, dict):
                continue
            ev = d.get("e")
            if ev == "markPriceUpdate":
                sym = d.get("s")
                try:
                    px = float(d["p"])
                    fr = float(d["r"]) if d.get("r") not in (None, "") else None
                    if px > 0:
                        self._mark[sym] = (px, fr, now)
                except (TypeError, ValueError, KeyError):
                    continue
            elif ev == "kline":
                k = d.get("k")
                sym = d.get("s")
                if not isinstance(k, dict) or not sym:
                    continue
                try:
                    t = int(k["t"])
                    c = float(k["c"])
                    closed = bool(k.get("x"))
                    key = (sym, k.get("i", ""))
                    bars = self._klines.setdefault(key, {})
                    bars[t] = (c, closed)
                    self._kline_at[key] = now
                    if len(bars) > 64:
                        for old in sorted(bars)[:-64]:
                            del bars[old]
                except (TypeError, ValueError, KeyError):
                    continue

    def _run(self):
        backoff = 2.0
        while not self._stop.is_set():
            s = None
            try:
                s = self._connect()
                backoff = 2.0
                last_ping = time.time()
                while not self._stop.is_set():
                    try:
                        op, pl = self._read_frame(s)
                    except (socket.timeout, TimeoutError):
                        if time.time() - last_ping >= 15:
                            self._send_ping()
                            last_ping = time.time()
                        # 2026-12-29：按需订阅后空仓时没有任何流，本来就收不到行情帧，
                        # 不能判成断线（否则每 30 秒重连刷告警、白耗连接）。
                        # 只有确实有订阅在等数据时，20 秒无帧才重连。
                        if self._subs and not self.healthy(20.0):
                            self._warn("超过 20 秒无行情帧，准备重连")
                            break
                        continue
                    if op == 0x8:
                        break
                    if op == 0x9:
                        mask = os.urandom(4)
                        s.sendall(bytes([0x8A, 0x80 | len(pl)]) + mask +
                                  bytes(b ^ mask[i % 4] for i, b in enumerate(pl)))
                        continue
                    if op in (0x1, 0x0, 0x2):
                        self._last_frame = time.time()
                        last_ping = self._last_frame
                        if op == 0x1:
                            self._handle(pl)
            except Exception as e:
                self._warn(f"连接中断 {type(e).__name__}: {str(e)[:100]}")
            finally:
                # 2026-12-31：断线后缓存一律作废（设计原则「缓存过期/断线返回 None」），
                # 否则重连期间仍可能用断线前的陈旧标记价/K线；持锁避免与 _ensure_stream 竞态。
                with self._lock:
                    self._sock = None
                    self._mark.clear()
                    self._kline_at.clear()
                    self._last_frame = 0.0
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
            if self._stop.is_set():
                break
            time.sleep(backoff)
            backoff = min(backoff * 1.5, 30.0)
        log.info("WebSocket 行情线程已退出")
