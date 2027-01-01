"""
币安 U 本位合约 API 客户端（自实现签名，无第三方 SDK 依赖）

设计要点：
1. 所有下单必须带 newClientOrderId —— 幂等，防网络超时重试导致重复开仓
2. 自动读取 exchangeInfo 的 stepSize / tickSize，数量价格按精度取整（否则报 -1111）
3. 监控 X-MBX-USED-WEIGHT-1M 响应头，接近上限自动降速
4. 支持 testnet，默认不连主网
"""
import hashlib
import hmac
import math
import os
import time
import logging
from collections import deque
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import requests

log = logging.getLogger(__name__)


def _param_str(v: Any) -> str:
    """请求参数转字符串。

    float 必须转定点：str(1.2e-05) = "1.2e-05"，币安会当成非法数字拒绝
    （小价格币如 SHIB/PEPE 的 triggerPrice 经常小于 1e-4，踩中就是挂不上保护单）。
    """
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return format(Decimal(str(v)), "f")
    return str(v)


MAINNET = "https://fapi.binance.com"
TESTNET = "https://testnet.binancefuture.com"

# 合约 API 权重上限（每分钟）
WEIGHT_LIMIT_1M = 2400
# 本地软上限：留 600 余量给突发，到线就先等，绝不硬撞 429/418
WEIGHT_SOFT_LIMIT = 1800

# 各接口权重（币安文档值）。用于本地预算和诊断统计
_ENDPOINT_WEIGHT = {
    ("GET", "/fapi/v2/balance"): 5,
    ("GET", "/fapi/v2/positionRisk"): 5,
    ("GET", "/fapi/v1/order"): 1,
    ("POST", "/fapi/v1/order"): 1,
    ("DELETE", "/fapi/v1/order"): 1,
    # Algo 条件单（止盈止损走这里）。
    # 2026-11-26：以前估值 5，实盘两个 bot 各自低估、叠加把出口 IP 刷到 418。
    # 币安 algo 系列权重高于普通下单，这里按保守值 40 计（宁可早限速，不硬撞封禁）。
    ("POST", "/fapi/v1/algoOrder"): 40,
    ("GET", "/fapi/v1/algoOrder"): 40,
    ("DELETE", "/fapi/v1/algoOrder"): 40,
    ("GET", "/fapi/v1/openAlgoOrders"): 40,
    ("DELETE", "/fapi/v1/allOpenOrders"): 1,
    ("GET", "/fapi/v1/openOrders"): 1,
    ("GET", "/fapi/v1/allOrders"): 5,
    ("GET", "/fapi/v1/premiumIndex"): 1,
    ("GET", "/fapi/v1/exchangeInfo"): 1,
    ("GET", "/fapi/v1/klines"): 1,          # RSI 过滤用（4h，limit 16）
    ("GET", "/fapi/v1/time"): 1,
    ("GET", "/fapi/v1/ping"): 1,
    ("POST", "/fapi/v1/leverage"): 1,
    ("POST", "/fapi/v1/marginType"): 1,
    ("GET", "/fapi/v1/userTrades"): 5,
    ("GET", "/fapi/v1/income"): 5,
    ("GET", "/fapi/v1/positionSide/dual"): 30,
}


class BinanceError(Exception):
    """币安业务错误（有 code / msg）"""

    def __init__(self, code: int, msg: str, http_status: int = 0):
        self.code = code
        self.msg = msg
        self.http_status = http_status
        super().__init__(f"[{code}] {msg} (http {http_status})")


class SharedWeightBook:
    """跨进程（两个 bot）共享的权重账本：避免各自为政叠加刷爆同一出口 IP。

    账本是一个 JSON 文件，记录本机近期 (时间戳, 权重) 列表。两个 bot 都写同一个
    文件，发请求前读合计 —— 这样第二个 bot 能看到第一个的用量，主动限速。

    用文件锁（msvcrt / fcntl）保证读写原子；锁不可用时退化为「无锁读写」，
    最坏情况只是偶尔少算一次，不影响正确性。
    """
    def __init__(self, path: str):
        self.path = path
        self._lock_file = path + ".lock"
        # 2026-11-29：跨进程锁拿不到时，至少保证「本进程内」串行，
        # 绝不退化成完全无锁（那样两个线程同时 append 会互相覆盖）。
        self._thread_lock = __import__("threading").Lock()
        # 确保锁文件非空：Windows msvcrt.locking 对空文件锁 1 字节会失败
        try:
            with open(self._lock_file, "a+") as _f:
                if os.path.getsize(self._lock_file) == 0:
                    _f.write("0")
        except Exception:
            pass

    def _lock(self):
        class _ThreadOnly:
            def __init__(self, tl): self.tl = tl
            def __enter__(self):
                self.tl.acquire()
                return self
            def __exit__(self, *a):
                self.tl.release()
                return False
        try:
            import msvcrt
            f = open(self._lock_file, "a+")
            # 2026-12-01：必须 seek(0)！msvcrt.locking 锁的是「当前文件指针
            # 位置」起的 1 字节，a+ 模式打开时指针在末尾，两个进程各自 open
            # 后锁的位置可能不同 → 实测两进程同时拿到锁 → 权重账本丢一半记录。
            f.seek(0)
            # LK_NBLCK 非阻塞 + 短重试，避免 LK_LOCK 阻塞 10 秒后抛异常
            for _ in range(10):
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    return _FileLock(f, msvcrt)
                except OSError:
                    __import__("time").sleep(0.05)
            f.close()          # 重试都失败：关掉句柄，不泄漏
        except Exception:
            pass
        try:
            import fcntl
            f = open(self._lock_file, "a+")
            f.seek(0)
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            return _FileLock(f, fcntl, True)
        except Exception:
            pass
        # 最后退化：只保进程内串行，并显式告警（不再静默）
        log.warning("共享权重账本跨进程锁不可用，退化为进程内锁：%s", self.path)
        return _ThreadOnly(self._thread_lock)

    def _jsonl_paths(self):
        """2026-12-01：每个进程写自己的 jsonl（按 PID 分文件），
        read 时合并所有文件。彻底消除跨进程 append 交错/覆盖。
        旧 .json 是读-改-写，两进程并发实测 600 条只剩 511。
        d 目录只保留最近 2 个窗口的文件，避免无限增长。"""
        d = self.path + ".d"
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
        me = os.path.join(d, f"{os.getpid()}.jsonl")
        others = []
        try:
            now = time.time()
            for fn in os.listdir(d):
                if not fn.endswith(".jsonl"):
                    continue
                p = os.path.join(d, fn)
                if p == me:
                    continue
                # 清理超过 5 分钟的进程文件（窗口只有 60 秒），避免堆积
                try:
                    if now - os.path.getmtime(p) > 300:
                        os.remove(p)
                        continue
                except Exception:
                    pass
                others.append(p)
        except Exception:
            pass
        return me, others

    def read(self, now: float, window: int = 60) -> int:
        import json
        total = 0
        # 1) 每进程独立 jsonl（每行一条 [t, w]），合并所有进程的文件
        _me, _others = self._jsonl_paths()
        for p in [_me] + _others:
            try:
                if not os.path.exists(p):
                    continue
                with open(p, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            t, w = json.loads(line)
                            if now - t <= window:
                                total += w
                        except Exception:
                            continue   # 半截行忽略，不影响其他记录
            except Exception:
                pass
        # 2) 旧 json 数组（迁移期兼容，超过窗口的条目已被 append 清理过）
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8") as f:
                    for t, w in json.load(f):
                        if now - t <= window:
                            total += w
        except Exception:
            pass
        return total

    def append(self, now: float, weight: int):
        import json
        try:
            # 一次 write + flush 就是原子 append（O_APPEND 语义）：
            # 两进程并发各写各的行，不会互相覆盖。
            _me, _ = self._jsonl_paths()
            with open(_me, "a", encoding="utf-8") as f:
                f.write(json.dumps([now, weight]) + chr(10))
        except Exception:
            pass


class _FileLock:
    def __init__(self, f, mod, is_flock=False):
        self.f, self.mod, self.is_flock = f, mod, is_flock

    @staticmethod
    def acquire(lock_path: str):
        """跨平台拿文件锁：Windows 用 msvcrt，Linux 用 fcntl。
        拿不到返回 None（调用方退化无锁）。msvcrt 必须 seek(0) 锁同一字节。"""
        # Windows
        try:
            import msvcrt
            f = open(lock_path, "a+")
            f.seek(0)
            for _ in range(10):
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    return _FileLock(f, msvcrt)
                except OSError:
                    __import__("time").sleep(0.05)
            f.close()
            log.warning("文件锁 %s 争用 0.5 秒仍拿不到，本次退化为无锁写入", lock_path)
            return None
        except Exception:
            pass
        # Linux / macOS：非阻塞 + 短重试，和 Windows 分支口径一致。
        # 2026-12-22：原来用阻塞 LOCK_EX，跨进程抢锁时会挂住调用线程
        # （实盘 _save 里同步执行，卡住 = 开仓流程阻塞）；改为 LOCK_EX|LOCK_NB
        # 短重试，拿不到就返回 None 让上层退化，绝不无限等。
        try:
            import fcntl
            f = open(lock_path, "a+")
            f.seek(0)
            for _ in range(10):
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return _FileLock(f, fcntl, True)
                except (BlockingIOError, OSError):
                    __import__("time").sleep(0.05)
            f.close()
            log.warning("文件锁 %s 争用 0.5 秒仍拿不到，本次退化为无锁写入", lock_path)
        except Exception:
            pass
        return None

    def __enter__(self): return self
    def release(self):
        try:
            if self.is_flock:
                import fcntl
                fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
            else:
                import msvcrt
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            self.f.close()
        except Exception:
            pass
    def __exit__(self, *a):
        self.release()
        return False


class BinanceFutures:
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        testnet: bool = False,
        recv_window: int = 5000,
        timeout: int = 10,
        offline: bool = False,
    ):
        self.api_key = api_key
        self.api_secret = api_secret
        self.base = TESTNET if testnet else MAINNET
        self.recv_window = recv_window
        self.timeout = timeout
        self.offline = offline
        self.session = requests.Session()
        self.session.headers.update({"X-MBX-APIKEY": api_key})
        # 关键：默认绕过系统代理（Windows 常见的 127.0.0.1:7897 代理，出口 IP
        # 很可能被币安封禁，导致所有请求 418/超时）。直连正常。
        # 确实需要代理时，设环境变量 BINANCE_PROXY=http://127.0.0.1:7897 显式指定。
        self.session.trust_env = False
        _proxy = os.environ.get("BINANCE_PROXY", "").strip()
        if _proxy:
            self.session.proxies.update({"http": _proxy, "https": _proxy})

        # 精度缓存 {symbol: {"step": Decimal, "tick": Decimal, "minQty": Decimal, "minNotional": Decimal, "qtyPrecision": int, "pricePrecision": int}}
        self._filters: Dict[str, Dict[str, Any]] = {}
        # 时间偏移（本机与服务器时差）。懒同步：第一次签名请求前才校准
        self._time_offset = 0
        self._time_synced = False
        # markPrice 短缓存 {symbol: (价格, 时间戳)}，避免同一币反复请求
        self._price_cache: Dict[str, tuple] = {}
        self._price_ttl = 3.0
        # 2026-12-26：WebSocket 行情缓存（标记价/资金费率/K线，零 REST 权重）。
        # 任何缓存过期或 WS 断线都自动回退 REST，绝不用旧价下单。
        # 设 BINANCE_MARKET_WS=0 可一键关闭 WS，全量回退 REST。
        self.ws_market = None
        if not offline and os.environ.get("BINANCE_MARKET_WS", "1").strip() != "0":
            try:
                from ws_market import WsMarket
                self.ws_market = WsMarket(testnet=testnet)
                self.ws_market.start()
            except Exception as e:
                log.warning("WebSocket 行情启动失败，回退 REST：%s", e)
                self.ws_market = None
        # exchangeInfo 是否已全量加载（只拉一次）；新上币种可强制重载（60s 节流）
        self._info_loaded = False
        self._info_reload_at = 0.0
        # 离线模式的虚拟账户
        self._off_equity = 500.0
        self._off_positions: Dict[str, Dict[str, Any]] = {}

        # ---------------- 日志限流 ----------------
        # 连接类错误（网络异常 / 5xx / 429 / 时间偏差）同类 60 秒最多一条，
        # 否则币安不可达时每笔单重试 3 次会把日志刷满
        self._warn_at: Dict[str, float] = {}

        # ---------------- 封禁 / 冷却 ----------------
        # 418 是 IP 封禁，重试只会让封禁时间翻倍（2 分钟 → 5 小时）。
        # 记下解封时间，期间所有请求直接本地失败，一个包都不发
        self._banned_until = 0.0
        self._cool_until = 0.0
        self._ban_logged = False

        # ---------------- 本地权重预算（滑动 60 秒）----------------
        # 服务端按 IP 每分钟 2400 计。发请求前先看自己的账，
        # 到软上限就等窗口释放，绝不硬撞 429/418
        self._w_win: deque = deque()          # [(时间戳, 权重)] —— 本地 fallback
        self._w_used_header = 0               # 最近一次服务端报的权重
        self._srv_header_at = 0.0              # 该快照的时间（超过60秒视为过期）
        self._last_warn = 0.0                 # 权重告警限流（10 秒一次）
        # 2026-11-26：跨 bot 共享权重账本（两 bot 同机同出口 IP，必须合力限速）
        _book = os.environ.get("BINANCE_WEIGHT_BOOK", "").strip()
        if not _book:
            # 默认放在两个 bot 目录的父目录，实盘/工作区都成立
            _book = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                ".binance_weight_book.json")
        self._shared_book = SharedWeightBook(_book) if not offline else None
        self._srv_high_since = 0.0            # 服务端权重高的起始时间（分级限速用）

        # ---------------- 接口调用统计（诊断「谁在刷接口」）----------------
        self._stat: Dict[str, int] = {}
        self._stat_since = time.time()

        # ---------------- 读接口短缓存 ----------------
        # 巡检 + 开仓 + 平仓可能在同一秒内重复查余额/持仓，
        # 缓存 1.5 秒能砍掉大量重复权重；下单后立即失效
        self._cache_ttl = 1.5
        self._bal_cache = None                # (时间戳, dict)
        self._pos_cache = None                # (时间戳, list)
        # 杠杆/保证金模式：带 TTL 的缓存（省权重，又能感知外部改动）
        # 永久跳过会让另一台机器/手动改的杠杆或逐仓模式永远不被发现 → 风控全错。
        self._config_cache_ttl = 300          # 5 分钟复核一次（每币每 5 分钟多 2 权重，可接受）
        self._lev_set = {}                    # {(symbol, leverage): 上次设置时间戳}
        self._mt_set = {}                     # {(symbol, isolated): 上次设置时间戳}
        # 持仓模式：None=未探测，False=单向(One-way)，True=双向(Hedge)
        # 单向模式下报单不能带 positionSide（会 -4061），双向模式下必须带且不能用 reduceOnly
        self._dual_side: Optional[bool] = None

        if offline:
            log.info("离线模式：不连接币安（回放/测试用，零 API 权重）")
            return

    # ------------------------------------------------------------------
    # 离线模拟（回放、单元测试用）
    # ------------------------------------------------------------------
    def _offline_response(self, method: str, path: str, params: Dict[str, Any]):
        m = method.upper()
        if path == "/fapi/v1/time":
            return {"serverTime": int(time.time() * 1000)}
        if path == "/fapi/v1/exchangeInfo":
            return {"symbols": [{"symbol": s, "quantityPrecision": 4,
                                 "pricePrecision": 6,
                                 "filters": [
                                     {"filterType": "LOT_SIZE", "stepSize": "0.0001",
                                      "minQty": "0.0001"},
                                     {"filterType": "PRICE_FILTER", "tickSize": "0.000001"},
                                     {"filterType": "MIN_NOTIONAL", "notional": "5"},
                                 ]} for s in ["BTCUSDT", "ETHUSDT"]]}
        if path == "/fapi/v2/balance":
            return [{"asset": "USDT", "balance": str(self._off_equity),
                     "availableBalance": str(self._off_equity),
                     "crossUnPnl": "0"}]
        if path == "/fapi/v2/positionRisk":
            want = (params or {}).get("symbol")
            out = []
            for sym, p in self._off_positions.items():
                if want and sym != want.upper():
                    continue
                out.append({"symbol": sym, "positionAmt": str(p["amount"]),
                            "entryPrice": str(p["entry"]), "markPrice": str(p["mark"]),
                            "unRealizedProfit": "0", "leverage": str(p.get("leverage", 3))})
            return out
        if path == "/fapi/v1/premiumIndex":
            sym = (params or {}).get("symbol", "")
            px = self._off_positions.get(sym, {}).get("mark", 1.0)
            return {"symbol": sym, "markPrice": str(px)}
        if path == "/fapi/v1/income":
            return []   # 离线回放没有已实现盈亏流水
        if path == "/fapi/v1/order":
            qty = float((params or {}).get("quantity", 0) or 0)
            sym = (params or {}).get("symbol", "")
            is_reduce = str((params or {}).get("reduceOnly", "")).lower() == "true"
            otype = (params or {}).get("type", "")
            if otype in ("STOP_MARKET", "TAKE_PROFIT_MARKET"):
                return {"orderId": int(time.time() * 1000) % 1000000, "status": "NEW"}
            if is_reduce:
                px = self._off_positions.get(sym, {}).get("mark", 1.0)
                self._off_positions.pop(sym, None)
            else:
                px = self._off_positions.get(sym, {}).get("mark", 1.0)
                side = (params or {}).get("side", "BUY")
                self._off_positions[sym] = {
                    "symbol": sym, "amount": qty if side == "BUY" else -qty,
                    "entry": px, "mark": px, "leverage": 3}
            return {"orderId": int(time.time() * 1000) % 1000000,
                    "avgPrice": str(px),
                    "executedQty": str(qty), "status": "FILLED"}
        if path == "/fapi/v1/allOpenOrders":
            return {"code": 200, "msg": "ok"}
        if path in ("/fapi/v1/leverage", "/fapi/v1/marginType"):
            return {"code": 200, "msg": "ok"}
        return {}

    # ------------------------------------------------------------------
    # 底层请求
    # ------------------------------------------------------------------
    def _sync_time(self, force: bool = False):
        """同步服务器时间，避免 -1021 timestamp outside recvWindow

        懒同步：只在第一次签名请求前调一次；force=True 用于 -1021 后强制重新校准。
        用短超时：失败也不影响下单（签名请求遇到 -1021 会自动重试）
        """
        if self.offline:
            return
        if self._time_synced and not force:
            return
        if self._banned_until > time.time():
            return          # 封禁期间一个包都不发
        try:
            r = self.session.get(f"{self.base}/fapi/v1/time", timeout=5)
            r.raise_for_status()
            server_ts = r.json()["serverTime"]
            self._time_offset = server_ts - int(time.time() * 1000)
            self._time_synced = True
            log.info("时间同步完成，偏移 %d ms", self._time_offset)
        except Exception as e:
            log.debug("时间同步失败（签名请求遇到 -1021 会自动重试）: %s", e)

    def _sign(self, params: Dict[str, Any]) -> str:
        query = urlencode(params, doseq=True)
        sig = hmac.new(
            self.api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return f"{query}&signature={sig}"

    # ------------------------------------------------------------------
    # 权重预算 / 统计
    # ------------------------------------------------------------------
    @staticmethod
    def _weight_of(method: str, path: str) -> int:
        return _ENDPOINT_WEIGHT.get((method.upper(), path), 1)

    def _warn_limited(self, key: str, msg: str, *args):
        """同类连接类警告 60 秒最多一条"""
        now = time.time()
        if now - self._warn_at.get(key, 0.0) < 60:
            return
        self._warn_at[key] = now
        log.warning(msg, *args)

    def _w_trim(self, now: float) -> int:
        """清掉 60 秒前的记录，返回「本进程」当前窗口已用权重

        注意：只算自己发的请求。服务端权重是整个 IP 共享的，
        如果同一出口 IP 上还有别的程序/机器在打币安，那个数字与本进程无关，
        拿它来限速只会把自己卡死（等 60 秒也没用，别人还在刷）。
        """
        while self._w_win and now - self._w_win[0][0] > 60:
            self._w_win.popleft()
        return sum(w for _, w in self._w_win)

    def _w_wait(self, path: str, weight: int, urgent: bool = False):
        """发请求前先卡「本进程」预算。到软上限就等窗口释放，宁可慢也不撞限频

        服务端每分钟清零，所以最多等 60 秒；超过 65 秒还降不下来
        （说明是别的进程/别的机器在同一 IP 上刷），就不再等，硬着头皮发，
        避免机器人被卡死。

        urgent=True 用于止损/止盈这类保护单：最多只等 5 秒。
        开仓后等 65 秒才挂止损 = 裸仓 65 秒，比撞一次限频危险得多。
        """
        # 服务端权重头：币安按整个出口 IP 计，含我们看不到的第三方。
        # >=2000 时非紧急请求退让一次（3 秒），给突发流量让路；不循环，
        # 否则服务端 60 秒内不降会把请求卡死 65 秒。保护单(urgent)不因此等待。
        # 2026-12-05：过期快照（>60秒没新响应）不算数，否则上次请求时
        # 的 2469 会让后续每个请求都白等 3 秒，即使 IP 权重早已恢复。
        _fresh = time.time() - getattr(self, "_srv_header_at", 0.0) < 60
        srv = (self._w_used_header or 0) if _fresh else 0
        # 2026-12-09：阈值随动态上限走（exchangeInfo 读到真实上限后，
        # 写死 2000 会在高上限测试网上白等 3 秒、低上限时退让太晚）。
        if srv >= WEIGHT_LIMIT_1M * 0.8 and not urgent:
            self._warn_limited("srv_high", "服务端权重 %d/%d 接近上限，非保护请求退让 3 秒",
                               srv, WEIGHT_LIMIT_1M)
            time.sleep(3.0)

        # 2026-12-04：服务端权重已爆表（>硬上限）时，非保护请求多等一会，
        # 不要在币安正在断连的窗口硬撞（日志里 ConnectionReset 10054
        # 就是这么来的）。保护单仍走 5 秒上限，宁可撞一次也不能裸仓。
        _srv_over = ((self._w_used_header or 0) > WEIGHT_LIMIT_1M
                     and time.time() - getattr(self, "_srv_header_at", 0.0) < 60)
        deadline = time.time() + (5 if urgent else (120 if _srv_over else 65))
        warned = False
        while True:
            now = time.time()
            own = self._w_trim(now)
            shared = self._shared_book.read(now) if self._shared_book else 0
            # 2026-12-04：服务端权重头必须纳入决策！旧版只用「我们自己发的
            # 请求预估权重」判断，第三方/旧版本 bot 把 IP 刷到 5546 时，
            # 账本里仍只有自己的 5 → 判定「没超限」照发 → 撞 ConnectionReset
            # /418。服务端头是币安按【整个出口 IP】算的真实值，取三者最大。
            # 2026-12-05：服务端权重头是【上次请求时】的快照，不会自己变。
            # 超过 60 秒没收到新响应就视为过期（那 60 秒窗口早已滚走），
            # 否则循环里拿旧值 2469 空等到 deadline，白白卡住请求线程。
            _srv_at = getattr(self, "_srv_header_at", 0.0)
            srv = (self._w_used_header or 0) if (now - _srv_at < 60) else 0
            used = max(own, shared, srv)
            if used + weight <= WEIGHT_SOFT_LIMIT:
                return
            # 2026-12-04：即使本进程和账本都没记录，服务端权重爆表时
            # 也不能早退放行——第三方刷爆 IP 时正是这种情况。
            if not self._w_win and not shared and not srv:
                return
            wait = (60 - (now - self._w_win[0][0]) + 0.2) if self._w_win else 3.0
            wait = min(wait, deadline - now)
            if wait <= 0.2:
                if srv > WEIGHT_LIMIT_1M and not urgent:
                    # 服务端仍爆表：非保护请求宁可跳过本次，也不能硬撞导致
                    # 418 封禁（封禁后两个 bot 全停，代价远大于漏一次查询）。
                    raise BinanceError(-1003,
                        f"服务端权重 {srv}/{WEIGHT_LIMIT_1M} 超限，"
                        f"跳过非保护请求 {path.rsplit('/', 1)[-1]}（保护单不受影响）")
                log.warning("共享权重预算 65 秒内降不下来（%d/%d），继续发送 %s",
                            used, WEIGHT_SOFT_LIMIT, path.rsplit("/", 1)[-1])
                return
            if not warned:
                warned = True
                log.warning("共享权重预算已满 %d/%d（本进程 %d），等 %.1fs 再发 %s",
                            used, WEIGHT_SOFT_LIMIT, own, wait, path.rsplit("/", 1)[-1])
            time.sleep(wait)

    def _w_record(self, path: str, weight: int, used_header: Optional[str]):
        """记录本次请求的权重消耗，并累计接口统计"""
        now = time.time()
        self._stat[path] = self._stat.get(path, 0) + 1
        self._w_win.append((now, weight))
        if self._shared_book:
            self._shared_book.append(now, weight)
        if used_header:
            try:
                self._w_used_header = int(used_header)
            except ValueError:
                pass
            else:
                self._srv_header_at = now   # 服务端权重快照时间

    def _w_diagnose(self, used: str):
        """服务端权重高时，判断是自己刷的还是别人刷的"""
        now = time.time()
        if now - self._last_warn < 60:
            return
        self._last_warn = now
        try:
            n = int(used)
        except (TypeError, ValueError):
            return
        own = self._w_trim(now)
        # 2026-12-08：同时给出「共享账本合计」（含另一个 bot 的用量）。
        # 旧版只打 own，用户看到「本进程5、服务端1928」无法判断是另一个
        # bot 还是出口 IP 上第三方。三个数一摆，责任一目了然。
        try:
            shared = self._shared_book.read(now) if self._shared_book else 0
        except Exception:
            shared = 0
        ratio = n / WEIGHT_LIMIT_1M * 100
        # 80% 以下正常波动，不刷日志
        if n < WEIGHT_LIMIT_1M * 0.8:
            return
        if own * 4 < n:
            # 自己几乎没用量，服务端却很高 → 同一 IP 上有别的程序/机器
            # 共享账本（两个 bot 合计）能解释大部分 → 本机；否则是外部
            _who = ("本机两个 bot 合计" if shared >= n * 0.8
                    else "本机以外的程序/共享出口 IP")
            log.warning(
                "API 权重 %d/%d（%.0f%%）：本进程 %d，本机共享账本 %d"
                "（含另一个 bot），差额 %d 来自【%s】。"
                "若 shared 也很小，说明是代理出口 IP 上别的用户/机器在刷"
                "（127.0.0.1 代理的上游节点可能是共享的）",
                n, WEIGHT_LIMIT_1M, ratio, own, shared,
                max(0, n - max(own, shared)), _who)
            # 2026-12-08：直接列出本机所有相关进程（PID/启动时间/命令行），
            # 一锤定音定位「是不是重复启动」。只在告警时执行（60秒一次）。
            try:
                import subprocess
                _ps = subprocess.run(
                    ["wmic", "process", "where",
                     "name='python.exe' or name='pythonw.exe'",
                     "get", "ProcessId,CreationDate,CommandLine", "/format:csv"],
                    capture_output=True, text=True, timeout=5).stdout
                _lines = [ln.strip() for ln in _ps.splitlines()
                          if ln.strip() and ("trader" in ln.lower()
                                             or "python" in ln.lower())][:12]
                log.warning("[权重诊断] 本机 python 进程(最多12条): %s", _lines)
                # 共享权重账本里记录的「其他进程」用量
                if self._shared_book:
                    log.warning("[权重诊断] 共享权重账本路径: %s",
                                getattr(self._shared_book, "path", "?"))
            except Exception as e:
                log.debug("枚举本机进程失败: %s", e)
        else:
            log.warning("API 权重 %d/%d（%.0f%%）已超 90%%，本进程近 60 秒用了 %d。"
                        "近 60s 请求: %s",
                        n, WEIGHT_LIMIT_1M, ratio, own, self._stat_desc())

    def _stat_desc(self, top: int = 5) -> str:
        if not self._stat:
            return "无"
        items = sorted(self._stat.items(), key=lambda kv: -kv[1])[:top]
        return " ".join(f"{p.rsplit('/', 1)[-1]}×{c}" for p, c in items)

    def _stat_maybe_flush(self):
        """每 60 秒打一行接口统计（只在有量或权重偏高时打，避免刷屏）"""
        now = time.time()
        if now - self._stat_since < 60:
            return
        total = sum(self._stat.values())
        if total >= 10 or self._w_used_header > WEIGHT_LIMIT_1M * 0.8:
            log.info("近 %d 秒共 %d 次请求（本进程权重 %d，服务端权重 %d/%d）: %s",
                     int(now - self._stat_since), total,
                     self._w_trim(now), self._w_used_header, WEIGHT_LIMIT_1M,
                     self._stat_desc())
        self._stat.clear()
        self._stat_since = now

    def _invalidate(self):
        """下单/撤单后账户状态变了，缓存必须立刻失效"""
        self._bal_cache = None
        self._pos_cache = None

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        signed: bool = True,
        max_retries: int = 3,
        urgent: bool = False,
    ) -> Any:
        raw_params = dict(params or {})
        # float 统一转定点字符串，避免 1.2e-05 这种科学计数法被币安拒绝
        params = {k: _param_str(v) for k, v in raw_params.items() if v is not None}
        if self.offline:
            return self._offline_response(method, path, raw_params)

        # 第一次签名请求前才校准时间：启动时不做任何网络请求
        if signed and not self._time_synced:
            self._sync_time()

        if signed:
            params["timestamp"] = int(time.time() * 1000) + self._time_offset
            params["recvWindow"] = self.recv_window

        # 封禁/冷却期间：直接本地失败，不发请求。
        # 418 期间每多发一个包，封禁时间都会再加长
        now0 = time.time()
        if self._banned_until > now0:
            left = int(self._banned_until - now0)
            if not self._ban_logged:
                self._ban_logged = True
                log.error("IP 处于币安封禁中，还需 %d 分 %d 秒。"
                          "期间不发任何请求（避免封禁被延长）", left // 60, left % 60)
            raise BinanceError(-1003, f"IP 封禁中，还需 {left} 秒", 418)
        if self._cool_until > now0:
            time.sleep(min(self._cool_until - now0, 30))
        self._ban_logged = False

        url = f"{self.base}{path}"
        last_err: Optional[Exception] = None

        weight = self._weight_of(method, path)

        for attempt in range(1, max_retries + 1):
            try:
                # 每次重试都重算时间戳：429 可能等 30-120 秒，
                # 用循环外算好的旧时间戳会直接 -1021
                if signed:
                    params["timestamp"] = int(time.time() * 1000) + self._time_offset
                # 发之前先看本地预算：到软上限就等窗口释放，
                # 从源头避免 429/418（事后 sleep 没用，权重已经花掉了）
                self._w_wait(path, weight, urgent)

                # 必须按真实 HTTP 方法发：撤单接口是 DELETE，
                # 当成 POST 发会 404，导致旧保护单永远撤不掉
                m = method.upper()
                q = self._sign(params) if signed else urlencode(params)
                full = f"{url}?{q}"
                if m == "GET":
                    resp = self.session.get(full, timeout=self.timeout)
                elif m == "DELETE":
                    resp = self.session.delete(full, timeout=self.timeout)
                elif m == "PUT":
                    resp = self.session.put(full, timeout=self.timeout)
                else:
                    resp = self.session.post(full, timeout=self.timeout)

                # 记账 + 接口统计（谁在刷接口一眼能看到）
                used = resp.headers.get("X-MBX-USED-WEIGHT-1M")
                self._w_record(path, weight, used)
                self._stat_maybe_flush()
                if used:
                    self._w_diagnose(used)

                if resp.status_code == 200:
                    return resp.json()

                # 4xx 业务错误：不重试（重试也没用，且可能重复下单）
                try:
                    body = resp.json()
                    code = body.get("code", -1)
                    msg = body.get("msg", resp.text)
                except Exception:
                    code, msg = -1, resp.text

                # -1021 时间不同步：重同步后重试
                if code == -1021:
                    self._warn_limited("time_drift", "时间戳偏差，重新同步时间")
                    self._sync_time(force=True)
                    params["timestamp"] = int(time.time() * 1000) + self._time_offset
                    continue

                # 418 = IP 封禁（权重超限），429 = 限频
                # 关键：418 绝不能重试！盲目重试只会延长封禁时间（可能从 2 分钟变成几小时）
                if resp.status_code in (418, 429):
                    ra = resp.headers.get("Retry-After", "")
                    try:
                        wait = int(ra)
                    except (ValueError, TypeError):
                        wait = 120 if resp.status_code == 418 else 30
                    if resp.status_code == 418:
                        # 记下解封时间：期间不再发包，否则封禁时间会越来越长
                        self._banned_until = time.time() + wait
                        self._ban_logged = False
                        raise BinanceError(
                            -1003,
                            f"IP 被币安封禁（418），需等 {wait} 秒（{wait/3600:.1f} 小时）。"
                            f"期间本程序不再发任何请求，避免封禁被延长",
                            418)
                    # 2026-12-09：429 后【绝不能在本次调用内重试】。
                    # 旧版 sleep(wait) 后 continue，最多重试3次 → 权重已经
                    # 爆表时还连发3个请求，越撞越深。设冷却期后直接抛，
                    # 让上层决定何时重试（保护单 urgent 会在 5 秒后自动重试）。
                    self._cool_until = time.time() + wait
                    self._warn_limited("429", "触发限频 429，冷却 %d 秒，本次不重试", wait)
                    raise BinanceError(code, msg, 429)

                # 5xx 服务端错误：退避重试
                if resp.status_code >= 500:
                    wait = 2 ** attempt
                    self._warn_limited("5xx", "HTTP %d，%d 秒后重试 (%d/%d)",
                                    resp.status_code, wait, attempt, max_retries)
                    time.sleep(wait)
                    last_err = BinanceError(code, msg, resp.status_code)
                    continue

                raise BinanceError(code, msg, resp.status_code)

            except (requests.Timeout, requests.ConnectionError) as e:
                wait = 2 ** attempt
                self._warn_limited("network", "网络异常 %s，%d 秒后重试 (%d/%d)",
                                   type(e).__name__, wait, attempt, max_retries)
                time.sleep(wait)
                last_err = e

        raise last_err if last_err else RuntimeError("请求失败")

    # ------------------------------------------------------------------
    # 交易规则 / 精度
    # ------------------------------------------------------------------
    def load_exchange_info(self, symbols: Optional[List[str]] = None):
        """加载交易对精度规则，缓存到 self._filters

        全量只拉一次（响应约 1MB，权重 1）。旧版每遇到一个新币种就重新拉一遍
        全量接口，频道里几百个币种等于打几百次 —— 这是 418 的重要来源之一
        """
        if self._info_loaded:
            return
        data = self._request("GET", "/fapi/v1/exchangeInfo", signed=False)
        # 2026-12-08：从 exchangeInfo 动态读取 REQUEST_WEIGHT 上限。
        # 测试网与主网限制可能不同，硬编码 2400 会让权重诊断失真
        # （日志明明是 TESTNET 却按主网 2400 判"超限"）。
        global WEIGHT_LIMIT_1M
        try:
            for _rl in data.get("rateLimits", []):
                if (_rl.get("rateLimitType") == "REQUEST_WEIGHT"
                        and _rl.get("interval") == "MINUTE"):
                    _lim = int(_rl.get("limit") or 0)
                    if _lim > 0:
                        global WEIGHT_SOFT_LIMIT
                        WEIGHT_LIMIT_1M = _lim
                        # 软上限 = 硬上限 - 600 余量（与默认值同策略）
                        WEIGHT_SOFT_LIMIT = max(1, _lim - 600)
                        log.info("从 exchangeInfo 读到权重上限 %d/分钟"
                                 "（%s）", _lim,
                                 "测试网" if self.base == TESTNET else "主网")
                        break
        except Exception as e:
            log.debug("读取权重上限失败，沿用默认 %d: %s",
                      WEIGHT_LIMIT_1M, e)
        for s in data["symbols"]:
            sym = s["symbol"]
            f = {"step": None, "tick": None, "minQty": None,
                 "minNotional": None,
                 "qtyPrecision": s.get("quantityPrecision", 8),
                 "pricePrecision": s.get("pricePrecision", 8),
                 # 2026-11-25：必须记录交易对状态。MMTUSDT 在测试网 exchangeInfo
                 # 里存在（744个之一）但 status=PENDING_TRADING，get_filters 以前
                 # 只查「在不在缓存」就放行 → 下单被币安 -1121 Invalid symbol 拒。
                 "status": s.get("status", "TRADING")}
            for flt in s["filters"]:
                t = flt["filterType"]
                # 2026-12-03：本 bot 全走 MARKET 单，币安按 MARKET_LOT_SIZE 校验
                # （step/minQty/maxQty 可与 LOT_SIZE 不同）。以前只读 LOT_SIZE，
                # 两者不一致的币种会被 -1111/-1013 拒单，maxQty 也从没校验。
                # 先读 LOT_SIZE 打底，再用 MARKET_LOT_SIZE 覆盖（若有）。
                if t == "MARKET_LOT_SIZE":
                    f["step"] = Decimal(flt["stepSize"])
                    f["minQty"] = Decimal(flt["minQty"])
                    _mx = flt.get("maxQty")
                    if _mx and Decimal(_mx) > 0:
                        f["maxQty"] = Decimal(_mx)
                # 2026-12-07：判 `not f.get("step")` 而不是 `is None`。
                # MARKET_LOT_SIZE 的 stepSize 常是 "0.00000000"，Decimal('0')
                # 不是 None → 旧判断让 LOT_SIZE 打底失效，step=0 导致
                # round_qty 完全不对齐（-1111）；且 LOT_SIZE 分支漏读 maxQty
                # → 只有 LOT_SIZE 的币 maxQty 截断失效。
                elif t == "LOT_SIZE" and not f.get("step"):
                    if flt.get("stepSize"):
                        f["step"] = Decimal(flt["stepSize"])
                    if flt.get("minQty"):
                        f["minQty"] = Decimal(flt["minQty"])
                    _lmx = flt.get("maxQty")
                    if _lmx and Decimal(_lmx) > 0 and not f.get("maxQty"):
                        f["maxQty"] = Decimal(_lmx)
                elif t == "PRICE_FILTER":
                    f["tick"] = Decimal(flt["tickSize"])
                elif t == "MIN_NOTIONAL":
                    f["minNotional"] = Decimal(flt.get("notional", "5"))
                # 2026-12-14：部分交易对改用 NOTIONAL 过滤器（字段名 minNotional，
                # 与 MIN_NOTIONAL 的 notional 不同）。旧版不认 → 退回默认 5U，
                # 名义不足时被币安 -4164 拒单（20U/100U 门槛的币全中）。
                elif t == "NOTIONAL":
                    _mn = flt.get("minNotional")
                    if _mn and Decimal(_mn) > 0:
                        f["minNotional"] = Decimal(_mn)
            self._filters[sym] = f
        self._info_loaded = True
        log.info("已加载 %d 个交易对的精度规则", len(self._filters))

    @staticmethod
    def _wilder_rsi(closes: list, period: int = 14) -> Optional[float]:
        """标准 Wilder RSI：SMA 初始化 + 逐根平滑。

        2026-12-04：真正的 Wilder RSI(14) 需要 period+1 个价格变化才能做
        1 次平滑；旧版 limit=period+2 去掉未收盘一根后只有 period 个变化，
        平滑循环为空，名为 Wilder、实为 SMA。改为 period+3 根 K 线 →
        period+2 个变化 → 平滑 2 次。
        """
        if len(closes) < period + 2:
            return None
        gains, losses = [], []
        for i in range(1, len(closes)):
            ch = closes[i] - closes[i - 1]
            gains.append(max(ch, 0.0))
            losses.append(max(-ch, 0.0))
        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period
        for i in range(period, len(gains)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0:
            return 100.0 if avg_gain > 0 else 50.0
        return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)

    def get_rsi(self, symbol: str, period: int = 14,
                interval: str = "4h") -> Optional[float]:
        """RSI(period) —— 默认 4 小时 K 线，14 周期。

        用于开仓前的极端行情过滤（RSI>90/<10 不做，>80 不做空，<20 不做多）。
        2026-12-26：优先读 WebSocket 的 <sym>@kline_<interval> 缓存（零 REST 权重）；
        WS 未就绪时 REST 拉 period+3 根作种子并喂回 WS 缓存，后续同币零权重。
        查询失败返回 None，让调用方放行（RSI 只是补充过滤，不能因它丢单）。
        """
        if self.ws_market is not None:
            try:
                closes = self.ws_market.kline_closes(symbol, interval, period + 3)
                r = self._wilder_rsi(closes or [], period)
                if r is not None:
                    return r
            except Exception as e:
                log.debug("WS RSI 读取失败 %s: %s", symbol, e)
        try:
            data = self._request("GET", "/fapi/v1/klines", {
                "symbol": symbol.upper(),
                "interval": interval,
                "limit": period + 3,
            }, signed=False)
            # 最后一根可能未收盘，去掉；只取已收盘的
            closes = [float(k[4]) for k in data[:-1]]
            if self.ws_market is not None:
                try:
                    # 只喂已收盘 K 线：data[-1] 可能未收盘，若当已收盘入缓存，
                    # 在 WS 下一帧覆盖前会让 RSI 多算一根、与 REST 口径短暂不一致。
                    self.ws_market.seed_klines(symbol, interval, data[:-1])
                except Exception:
                    pass
            return self._wilder_rsi(closes, period)
        except Exception as e:
            log.debug("RSI 查询失败 %s: %s", symbol, e)
            return None

    def get_filters(self, symbol: str) -> Dict[str, Any]:
        symbol = symbol.upper()
        # 离线模式：任何币种都给一套通用规则，不查 exchangeInfo
        # （回放时数据里几百个币种，不可能逐个预置）
        if self.offline and symbol not in self._filters:
            self._filters[symbol] = {
                "step": Decimal("0.0001"), "tick": Decimal("0.000001"),
                "minQty": Decimal("0.0001"), "minNotional": Decimal("5"),
                "qtyPrecision": 4, "pricePrecision": 6, "status": "TRADING",
            }
        if symbol not in self._filters:
            # 启动后新上线的币种不在全量缓存里。强制重载一次，60 秒节流，
            # 避免频道里出现脏 symbol 时反复拉 1MB 的 exchangeInfo
            if self._info_loaded and time.time() - self._info_reload_at > 60:
                self._info_reload_at = time.time()
                self._info_loaded = False
                log.info("精度缓存里没有 %s，重新加载 exchangeInfo", symbol)
            self.load_exchange_info([symbol])
        if symbol not in self._filters:
            raise BinanceError(-1, f"交易对 {symbol} 不存在或未在合约市场上市")
        f = self._filters[symbol]
        # 非正常交易状态（PENDING_TRADING / SETTLING / BREAK / HALT 等）：
        # 交易所会收单但立即 -1121 / -1013 拒绝。提前拦掉，给出清晰原因，
        # 避免「检查过、下单才失败」以及后续 TPSL 因无 pending 被丢。
        st = (f.get("status") or "TRADING").upper()
        if st != "TRADING":
            # 状态可能刚刚变化（PENDING_TRADING → TRADING 开盘了）。缓存里的旧状态
            # 会导致一直拒绝。带节流重载一次 exchangeInfo（60秒），让开盘币种
            # 在最多 60 秒内自动恢复交易，不必重启程序。
            if self._info_loaded and time.time() - self._info_reload_at > 60:
                self._info_reload_at = time.time()
                self._info_loaded = False
                log.info("%s 状态 %s，重载 exchangeInfo 确认是否已开盘", symbol, st)
                self.load_exchange_info([symbol])
                f = self._filters.get(symbol, f)
                st = (f.get("status") or "TRADING").upper()
            if st != "TRADING":
                raise BinanceError(
                    -1, f"交易对 {symbol} 当前状态 {st}，不可下单"
                        f"（在 exchangeInfo 里但未开盘/已暂停/交割中）")
        return f

    def round_qty(self, symbol: str, qty: float) -> float:
        """数量向下取整到 stepSize（必须向下，向上会超出余额）

        低于 minQty 时返回 0.0，让调用方明确拒绝，而不是下单后收到 -1013
        """
        f = self.get_filters(symbol)
        step = f["step"]
        if not step:
            result = round(qty, f["qtyPrecision"])
        else:
            d = Decimal(str(qty))
            n = (d / step).to_integral_value(rounding=ROUND_DOWN)
            result = float(n * step)
        if f.get("minQty") is not None and result < float(f["minQty"]):
            return 0.0
        # 2026-12-03：超过该交易对单笔最大量会被币安 -1111 拒。截断到 maxQty
        # （向下取整到 step），而不是直接发出去被拒。
        _mx = f.get("maxQty")
        if _mx is not None and result > float(_mx):
            _d = Decimal(str(float(_mx)))
            _n = (_d / step).to_integral_value(rounding=ROUND_DOWN) if step else _d
            result = float(_n * step) if step else float(_d)
        return result

    def round_price(self, symbol: str, price: float, mode: str = "down") -> float:
        """价格取整。

        mode="down" 向下（数量/止盈用它，成交概率更高）
        mode="up"   向上（空单止损用它：止损在入场价上方，向上取整 = 离入场更远，
                    不会被一个 tick 的误差提前扫掉）
        """
        f = self.get_filters(symbol)
        tick = f["tick"]
        if not tick:
            return round(price, f["pricePrecision"])
        d = Decimal(str(price))
        rounding = ROUND_UP if mode == "up" else ROUND_DOWN
        n = (d / tick).to_integral_value(rounding=rounding)
        return float(n * tick)

    # ------------------------------------------------------------------
    # 账户 / 持仓
    # ------------------------------------------------------------------
    def get_balance(self, asset: str = "USDT", fresh: bool = False) -> Dict[str, float]:
        """账户权益。带 1.5 秒缓存：巡检/开仓/平仓常在同一秒重复查，白花 5 权重"""
        now = time.time()
        if not fresh and self._bal_cache and now - self._bal_cache[0] < self._cache_ttl:
            return dict(self._bal_cache[1])
        data = self._request("GET", "/fapi/v2/balance")
        out = {"total": 0.0, "available": 0.0, "unrealized": 0.0}
        for b in data:
            if b["asset"] == asset:
                out = {
                    "total": float(b["balance"]),
                    "available": float(b["availableBalance"]),
                    "unrealized": float(b["crossUnPnl"]),
                }
                break
        self._bal_cache = (now, out)
        return dict(out)

    def get_realized_pnl(self, symbol: str, since_ms: int,
                         limit: int = 1000) -> float:
        """某币自 since_ms 起的净盈亏（已实现盈亏 + 手续费 + 资金费）。

        用途：仓位被交易所止盈/止损单平掉时（不在 Executor.close 路径里），
        把盈亏补记进风控，否则连亏/日亏熔断在这条主要离场路径上完全失效。
        必须把 COMMISSION（手续费）和 FUNDING_FEE（资金费）一起算进来 ——
        只算 REALIZED_PNL 会低估亏损，导致熔断该触发时不触发。
        币安 income 接口的 incomeType 不支持传多个，所以不传该参数、拉全量后本地过滤。
        查不到返回 0.0，由调用方决定是否记为一笔。
        """
        # 2026-12-03：默认 20 条太少——长持仓的资金费每 8 小时一条，
        # 几天就超 20 条，早于 since_ms 的 REALIZED_PNL 会被挤掉 →
        # 盈亏补记偏低、熔断该触发不触发。改默认 1000（币安上限）并翻页。
        params = {"symbol": symbol.upper(), "startTime": int(since_ms),
                  "limit": min(1000, max(1, limit))}
        rows = []
        try:
            while True:
                page = self._request("GET", "/fapi/v1/income", params)
                if not page:
                    break
                rows.extend(page)
                if len(page) < params["limit"]:
                    break
                # 2026-12-05：分页推进 startTime 到上一页最后一笔【之后】。
                # 旧代码只设 endTime=page[-1].time，income 接口返回闭区间
                # [startTime, endTime] → endTime 那一笔在下一页重复出现，
                # 长持仓跨多页时盈亏被重复累加、补记翻倍、熔断误触发。
                _last_t = int(page[-1].get("time", 0))
                if not _last_t or _last_t <= int(params.get("startTime", 0)):
                    break
                params["startTime"] = _last_t + 1   # 毫秒时间戳，+1 避开重复
        except Exception:
            if not rows:
                return 0.0
        PNL_TYPES = ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE")
        total = 0.0
        for r in rows or []:
            if r.get("incomeType") not in PNL_TYPES:
                continue
            if symbol and r.get("symbol", "").upper() != symbol.upper():
                continue
            try:
                total += float(r.get("income", 0))
            except (ValueError, TypeError):
                continue
        return total

    def get_positions(self, symbol: Optional[str] = None,
                      fresh: bool = False) -> List[Dict[str, Any]]:
        """持仓。带 1.5 秒缓存；下单/撤单后由 _invalidate() 立即失效"""
        now = time.time()
        cache = self._pos_cache
        if not fresh and cache and now - cache[0] < self._cache_ttl:
            rows = cache[1]
        else:
            params = {"symbol": symbol.upper()} if symbol else {}
            data = self._request("GET", "/fapi/v2/positionRisk", params)
            rows = []
            for p in data:
                amt = float(p["positionAmt"])
                if abs(amt) < 1e-12:
                    continue
                rows.append({
                    "symbol": p["symbol"],
                    "amount": amt,
                    "side": "LONG" if amt > 0 else "SHORT",
                    "entry": float(p["entryPrice"]),
                    "mark": float(p["markPrice"]),
                    "unrealized": float(p["unRealizedProfit"]),
                    "leverage": int(p["leverage"]),
                    # isolated=逐仓（单仓爆仓只亏该仓保证金），cross=全仓
                    "margin_type": str(p.get("marginType", "")).lower(),
                })
            # 只有全量查询才写缓存（带 symbol 的只是子集）
            if not symbol:
                self._pos_cache = (now, rows)
        if symbol:
            up = symbol.upper()
            return [r for r in rows if r["symbol"] == up]
        return [dict(r) for r in rows]

    def get_position_mode(self, force: bool = False) -> bool:
        """账户是双向持仓(hedge)还是单向(one-way)。结果缓存，force 时强制重查

        这个区别很关键：
          单向：报单**不能**带 positionSide（带了报 -4061），平仓用 reduceOnly
          双向：报单**必须**带 positionSide，且不能同时用 reduceOnly
        搞错了 → 开仓成功但止盈止损全部挂不上（裸仓）
        """
        if self._dual_side is None or force:
            try:
                d = self._request("GET", "/fapi/v1/positionSide/dual")
                self._dual_side = bool(d.get("dualSidePosition"))
                log.info("持仓模式：%s", "双向(hedge)" if self._dual_side else "单向(one-way)")
            except Exception as e:
                # 2026-12-03：查失败时【不能缓存】False。以前赋 self._dual_side=False
                # 会永久记住「单向」——若账户实际是双向（或 network 抖动发生在
                # 切换模式后），所有止盈止损单都带错参数被 -4061 拒 → 裸仓。
                # 临时按单向返回保证流程不中断，但下次调用仍会重查。
                log.warning("查询持仓模式失败（%s），本次临时按单向处理（不缓存，下次重查）", e)
                return False
        return self._dual_side

    def set_leverage(self, symbol: str, leverage: int):
        """设置杠杆。同一币种同一杠杆短时间内跳过（省权重），带 TTL 复核。

        - 吞掉 -4046（"已设为该值"）：与 set_margin_type 对称。
          币安端杠杆可能已被手动/另一台机器设成同值，第一次下发会被 -4046 拒，
          以前当异常抛出 → executor 放弃开仓 → 明明杠杆正确却丢单。
        - 缓存带 TTL：永久跳过会让外部改动（手动、双机共用账户、币安风控重置）
          永远不被感知，程序以为 3x 实际可能是 5x，风控全算错。
        """
        key = (symbol.upper(), int(leverage))
        now = time.time()
        cached = self._lev_set.get(key)
        if cached is not None and now - cached < self._config_cache_ttl:
            return {"msg": "cached"}
        try:
            r = self._request("POST", "/fapi/v1/leverage",
                              {"symbol": symbol.upper(), "leverage": leverage})
        except BinanceError as e:
            if e.code == -4046:   # No need to change leverage
                self._lev_set[key] = now
                return {"msg": "leverage unchanged"}
            raise
        self._lev_set[key] = now
        return r

    def set_margin_type(self, symbol: str, isolated: bool = True):
        """设置逐仓/全仓。带 TTL 缓存；已是该模式时币安返回 -4046，忽略。

        逐仓是风控根基（单仓爆仓不牵连其它仓），所以缓存不能永久：
        另一台机器或手动把模式改成全仓后，必须在 TTL 内重新下发纠正。
        """
        key = (symbol.upper(), bool(isolated))
        now = time.time()
        cached = self._mt_set.get(key)
        if cached is not None and now - cached < self._config_cache_ttl:
            return {"msg": "cached"}
        try:
            r = self._request("POST", "/fapi/v1/marginType", {
                "symbol": symbol.upper(),
                "marginType": "ISOLATED" if isolated else "CROSSED",
            })
        except BinanceError as e:
            if e.code == -4046:  # No need to change margin type
                self._mt_set[key] = now
                return {"msg": "margin type unchanged"}
            raise
        self._mt_set[key] = now
        return r

    # ------------------------------------------------------------------
    # 下单
    # ------------------------------------------------------------------
    def market_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        client_order_id: str,
        reduce_only: bool = False,
        position_side: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        市价单。side: BUY / SELL
        client_order_id 必须唯一 —— 币安会对相同 ID 拒绝重复提交（-4116 Duplicate order sent）
        这正是我们要的幂等保护：网络超时重试时，第二次会拿到 -4116，
        此时说明第一次其实成功了，直接查订单状态返回即可。
        """
        q = self.round_qty(symbol, quantity)
        if q <= 0:
            raise BinanceError(
                -1, f"{symbol} 下单数量 {quantity} 取整后为 0（低于该交易对最小下单量）")
        # 2026-12-03：币安偶发 HTTP 200 + 空 body → resp.json() 返回 None。
        # 以前直接往上传递，调用方 order.get() 抛含糊的 AttributeError
        # （实盘 NVDAUSDT「'NoneType' object has no attribute 'get'」）。
        # 在这里转成明确错误，让上层走正常失败路径。

        params = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "type": "MARKET",
            "quantity": q,
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        if position_side:
            params["positionSide"] = position_side.upper()

        # 按账户持仓模式调整参数：
        #   双向(hedge)：必须带 positionSide，且**不能**用 reduceOnly
        #   单向(one-way)：不能带 positionSide，平仓用 reduceOnly
        # 搞反了会 -4061 / -1106，单子直接下不出去
        hedge = self.get_position_mode()
        if hedge:
            params.pop("reduceOnly", None)
            if position_side:
                ps = position_side
            elif reduce_only:
                ps = "LONG" if side.upper() == "SELL" else "SHORT"
            else:
                ps = "LONG" if side.upper() == "BUY" else "SHORT"
            params["positionSide"] = ps.upper()
        else:
            params.pop("positionSide", None)

        try:
            # 2026-12-08：市价单含开仓/紧急平仓，属保护操作，必须 urgent，
            # 否则权重爆表时被跳过 → 仓位已开却没下成单/平不掉。
            r = self._request("POST", "/fapi/v1/order", params, urgent=True)
            if not isinstance(r, dict):
                # HTTP 200 空 body：不能当成功，更不能让调用方 .get() 崩
                raise BinanceError(-1,
                    f"{symbol} 市价单返回空响应（可能已成交但无回执，"
                    f"请查持仓确认，勿重复下单）")
            self._invalidate()          # 持仓变了，余额/持仓缓存立即失效
            return r
        except BinanceError as e:
            # -4061：持仓模式参数对不上（可能被外部切换）。
            # 以前直接取反并永久缓存，若 -4061 是别的原因（参数错）会把正确模式翻错。
            # 改为强制重查交易所真实模式，按真实值重试。
            if e.code == -4061:
                self._dual_side = self.get_position_mode(force=True)
                if self._dual_side:
                    params.pop("reduceOnly", None)
                    # 2026-12-04：双向模式下 positionSide 是【仓位方向】不是
                    # 【交易方向】。旧版没传 position_side 时按 side 推：
                    # 平多仓(SELL)会被推成 SHORT → 币安当作「开空仓」而非平多，
                    # 仓位直接翻倍。必须按仓位方向推，和主路径完全一致：
                    # 平多(SELL, reduce_only)→LONG；平空(BUY, reduce_only)→SHORT。
                    if position_side:
                        ps = position_side
                    elif reduce_only:
                        ps = "LONG" if side.upper() == "SELL" else "SHORT"
                    else:
                        ps = "LONG" if side.upper() == "BUY" else "SHORT"
                    params["positionSide"] = ps.upper()
                else:
                    params.pop("positionSide", None)
                    if reduce_only:
                        params["reduceOnly"] = "true"
                log.warning("持仓模式判断有误(-4061)，按%s模式重试 %s",
                            "双向" if self._dual_side else "单向", client_order_id)
                r = self._request("POST", "/fapi/v1/order", params, urgent=True)
                self._invalidate()
                return r
            if e.code == -4116:
                log.warning("订单 %s 已存在（幂等命中），查询实际状态", client_order_id)
                # 幂等命中说明这笔订单状态已变（第一次提交过），缓存的持仓/余额
                # 可能是提交前的旧快照，必须失效，否则风控在 1.5 秒窗口内看到陈旧持仓。
                self._invalidate()
                try:
                    return self.get_order(symbol, client_order_id)
                except Exception as e2:
                    # 市价单成交后已不在 open orders，origClientOrderId 常查不到。
                    # -4116 明确表示「这个 clientOrderId 提交过」，第一次很可能已成交。
                    # 此时绝不能简单 raise：上层会当开仓失败、不挂保护 → 裸仓。
                    # 改查持仓：若本方向有仓，说明第一次成功了，合成成交结果返回，
                    # 让上层照常挂保护单、写 pending。
                    log.warning("按订单号查询失败(%s)，改查持仓确认是否已成交", e2)
                    try:
                        want_long = side.upper() == "BUY"
                        for p in self.get_positions(symbol, fresh=True):
                            amt = abs(float(p.get("amount", 0)))
                            is_long = float(p.get("amount", 0)) > 0
                            # 2026-12-03：reduce_only 平仓单必须匹配【反向】持仓
                            # （平多=SELL对应 LONG 仓，平空=BUY对应 SHORT 仓）。
                            # 旧版 `or reduce_only` 让任何持仓都匹配 → 只有多仓时
                            # 平空单被误判「已成交」，实际仓位没平还发成功邮件。
                            _side_ok = ((not is_long) if want_long else is_long)                                 if reduce_only else (is_long == want_long)
                            if amt > 0 and _side_ok:
                                return {
                                    "orderId": -1, "executedQty": amt,
                                    # 2026-12-03：entry=0 时旧代码兜底成 1，
                                    # 兜底 SL/TP 会按 1 算（0.93/1.07），与真实价
                                    # 差几个数量级 → 挂上去立即触发平仓。改用
                                    # 标记价；连标记价都没有就放弃合成（让上层报错）。
                                    "avgPrice": (float(p.get("entry", 0))
                                                 or float(p.get("mark", 0))),
                                    "status": "FILLED", "idempotent_recovered": True,
                                }
                    except Exception as e3:
                        log.error("幂等核对持仓也失败: %s", e3)
                raise

    def limit_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        client_order_id: str,
        position_side: Optional[str] = None,
    ) -> Dict[str, Any]:
        """限价单（GTC）。挂单跟单用：价格不触及就一直挂着等成交。

        与 market_order 同一套持仓模式处理（双向带 positionSide，
        单向不带），价格按 tick 向下取整（买单不会因取整变贵）。
        """
        q = self.round_qty(symbol, quantity)
        if q <= 0:
            raise BinanceError(
                -1, f"{symbol} 限价单数量 {quantity} 取整后为 0"
                    f"（低于该交易对最小下单量）")
        p = self.round_price(symbol, price)
        if p <= 0:
            raise BinanceError(-1, f"{symbol} 限价单价格 {price} 取整后为 0")
        params = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "type": "LIMIT",
            "timeInForce": "GTC",
            "quantity": q,
            "price": p,
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
        }
        if position_side:
            params["positionSide"] = position_side.upper()
        return self._request("POST", "/fapi/v1/order", params, signed=True)

    def get_order(self, symbol: str, client_order_id: str) -> Dict[str, Any]:
        """按 clientOrderId 查订单，用于幂等重试后确认实际状态。
        先查普通单，查不到再查 Algo 条件单（止盈止损走 algo 接口）。
        """
        sym = symbol.upper()
        try:
            return self._request("GET", "/fapi/v1/order", {
                "symbol": sym, "origClientOrderId": client_order_id,
            })
        except BinanceError as e:
            if e.code not in (-2013, -2011):   # 订单不存在
                raise
            r = self._request("GET", "/fapi/v1/algoOrder", {
                "symbol": sym, "clientAlgoId": client_order_id,
            })
            if isinstance(r, dict):
                r.setdefault("orderId", r.get("algoId", ""))
                r.setdefault("stopPrice", r.get("triggerPrice"))
            return r

    def _place_protection(
        self,
        kind: str,
        symbol: str,
        position_side: str,
        stop_price: float,
        client_order_id: str,
        working_type: str = "MARK_PRICE",
    ) -> Dict[str, Any]:
        """挂保护单（STOP_MARKET / TAKE_PROFIT_MARKET + closePosition）

        关键点：positionSide 只在「双向持仓」模式下传。
        单向模式下传了会被币安拒（-4061），导致止盈止损一个都挂不上 → 裸仓。
        """
        hedge = self.get_position_mode()
        close_side = "SELL" if position_side.upper() == "LONG" else "BUY"
        # 取整方向：SELL 单向下、BUY 单向上。
        # 对止损 = 远离入场价（不会被一个 tick 提前扫掉）；
        # 对止盈 = 靠近入场价（更容易成交）。两个都符合预期。
        px = self.round_price(symbol, stop_price,
                              mode="down" if close_side == "SELL" else "up")
        # 币安已把条件单（STOP_MARKET/TAKE_PROFIT_MARKET）迁到 Algo Order 接口：
        #   POST /fapi/v1/algoOrder，必须带 algotype=CONDITIONAL，价格参数是
        #   triggerPrice（不再是 stopPrice），幂等参数是 clientAlgoId。
        # 旧接口会报 -4120 Order type not supported。
        params = {
            "symbol": symbol.upper(),
            "side": close_side,
            "type": "STOP_MARKET" if kind == "SL" else "TAKE_PROFIT_MARKET",
            "algotype": "CONDITIONAL",
            "triggerPrice": px,
            "closePosition": "true",
            "workingType": working_type,
            "clientAlgoId": client_order_id,
        }
        if hedge:
            params["positionSide"] = position_side.upper()

        def _norm(resp: Dict[str, Any]) -> Dict[str, Any]:
            """统一响应字段：调用方按 orderId / stopPrice 取值"""
            if isinstance(resp, dict):
                resp.setdefault("orderId", resp.get("algoId", ""))
                resp.setdefault("stopPrice", resp.get("triggerPrice", px))
            return resp

        try:
            # urgent：保护单优先，不能因为权重预算排队等 65 秒（等于裸仓）
            r = self._request("POST", "/fapi/v1/algoOrder", params, urgent=True)
            self._invalidate()
            return _norm(r)
        except BinanceError as e:
            # -4061：强制重查真实持仓模式再重试（不盲目取反，避免翻错）
            if e.code == -4061:
                self._dual_side = self.get_position_mode(force=True)
                if self._dual_side:
                    params["positionSide"] = position_side.upper()
                else:
                    params.pop("positionSide", None)
                log.warning("%s %s positionSide 被拒(-4061)，按%s模式重试",
                            symbol, kind, "双向" if self._dual_side else "单向")
                r = self._request("POST", "/fapi/v1/algoOrder", params, urgent=True)
                self._invalidate()
                return _norm(r)
            if e.code == -4116:
                log.warning("%s单 %s 已存在，查询状态", kind, client_order_id)
                try:
                    return _norm(self.get_order(symbol, client_order_id))
                except Exception:
                    pass
            raise

    def stop_loss(
        self,
        symbol: str,
        position_side: str,
        stop_price: float,
        client_order_id: str,
        working_type: str = "MARK_PRICE",
    ) -> Dict[str, Any]:
        """止损单：STOP_MARKET + closePosition=true

        position_side: 当前持仓方向 LONG / SHORT（平仓方向自动反向）
        """
        return self._place_protection("SL", symbol, position_side, stop_price,
                                      client_order_id, working_type)

    def take_profit(
        self,
        symbol: str,
        position_side: str,
        stop_price: float,
        client_order_id: str,
        # 2026-12-23：止盈按最新价触发（CONTRACT_PRICE），盘口到价即落袋，
        # 避免标记价滞后错过止盈；止损仍用 MARK_PRICE 抗插针、与强平同基准。
        working_type: str = "CONTRACT_PRICE",
    ) -> Dict[str, Any]:
        """止盈单：TAKE_PROFIT_MARKET + closePosition=true + 最新价触发"""
        return self._place_protection("TP", symbol, position_side, stop_price,
                                      client_order_id, working_type)

    @staticmethod
    def _algo_list(resp: Any) -> List[Dict[str, Any]]:
        """openAlgoOrders 正常返回数组；兼容被包成 {orders/rows/data: [...]} 的情况"""
        if isinstance(resp, dict):
            for k in ("orders", "rows", "data"):
                if isinstance(resp.get(k), list):
                    return resp[k]
            return []
        return list(resp or [])

    def cancel_all(self, symbol: str) -> Any:
        """撤掉该币所有挂单：普通单批量撤，Algo 条件单（止盈止损）逐个撤。
        币安没有批量撤 algo 的端点，只能先查 openAlgoOrders 再按 algoId 删。
        """
        sym = symbol.upper()
        out: Dict[str, Any] = {}
        # 2026-12-08：[CANCEL_DIAG] 撤单失败根因诊断日志。
        # 只在【有 algo 单要撤】或【撤单失败】时打，正常无挂单不刷屏。
        try:
            # 2026-12-08：同样必须 urgent——改单前撤旧普通挂单也是保护操作。
            out["regular"] = self._request("DELETE", "/fapi/v1/allOpenOrders",
                                           {"symbol": sym}, urgent=True)
            log.debug("[CANCEL_DIAG] %s 撤普通单 OK", sym)
        except BinanceError as e:
            # -2011 没有挂单，属正常
            if e.code != -2011:
                log.warning("[CANCEL_DIAG] %s 撤普通单失败 code=%s http=%s msg=%s",
                            sym, e.code, getattr(e, "http_status", None), e)
        algos = []
        try:
            algos = self._algo_list(
                self._request("GET", "/fapi/v1/openAlgoOrders", {"symbol": sym},
                              urgent=True))
            # 打印撤单前的完整快照：type/algoId/triggerPrice/status/clientAlgoId
            if algos:
                log.warning("[CANCEL_DIAG] %s 撤单前 algo 快照(%d张): %s",
                            sym, len(algos),
                            [{k: a.get(k) for k in
                              ("algoId", "orderType", "triggerPrice",
                               "algoStatus", "side", "clientAlgoId")}
                             for a in algos])
        except BinanceError as e:
            log.warning("[CANCEL_DIAG] %s 查询 openAlgoOrders 失败 "
                        "code=%s http=%s msg=%s",
                        sym, e.code, getattr(e, "http_status", None), e)
        n = 0
        for a in algos:
            aid = a.get("algoId")
            if not aid:
                log.warning("[CANCEL_DIAG] %s algo 单无 algoId，跳过: %s", sym, a)
                continue
            try:
                # 2026-12-08：撤旧保护单本身就是保护操作，必须 urgent！
                # 12-04 加的「权重爆表跳过非保护请求」把撤单当成普通请求
                # 跳过(-1003)，但查询(urgent)成功→看到旧单还在→误报
                # 「撤旧保护单未确认」并放弃改单（多个币先后告警的根因）。
                self._request("DELETE", "/fapi/v1/algoOrder",
                              {"symbol": sym, "algoId": aid}, urgent=True)
                n += 1
                log.debug("[CANCEL_DIAG] %s 撤 algo OK id=%s type=%s",
                            sym, aid, a.get("orderType"))
            except BinanceError as e:
                log.warning("[CANCEL_DIAG] %s 撤 algo 失败 id=%s type=%s "
                            "code=%s http=%s msg=%s",
                            sym, aid, a.get("orderType"), e.code,
                            getattr(e, "http_status", None), e)
            except Exception as e:
                log.warning("[CANCEL_DIAG] %s 撤 algo 非Binance异常 id=%s %s: %s",
                            sym, aid, type(e).__name__, e)
        out["algo_cancelled"] = n
        self._invalidate()
        # 2026-12-11：撤保护单是重大仓位变动，必须 INFO 可见——
        # 旧版只在 debug 打，用户完全看不到止损止盈单被撤（TAG 事故）。
        if algos or n:
            log.info("🧹 %s 已撤保护单：algo %d 张%s",
                     sym, n, ("（撤单失败请查 warning）" if len(algos) != n else ""))
        return out

    def cancel_algo(self, symbol: str, algo_id: str) -> bool:
        """单独撤一张 Algo 条件单（按 algoId）。成功/已不存在返回 True。

        2026-12-08：移损只动 SL 时用这个，避免为了撤一张 SL 去查
        openAlgoOrders（40 权重）+ 逐张撤（40×N）。省 160+ 权重/次。
        -2011（单子已不存在）视为成功——目标状态已达成。
        """
        try:
            self._request("DELETE", "/fapi/v1/algoOrder",
                          {"symbol": symbol.upper(), "algoId": algo_id},
                          urgent=True)
            self._invalidate()
            return True
        except BinanceError as e:
            if e.code == -2011:      # 单子已不存在 = 目标状态已达成
                return True
            log.warning("[CANCEL_DIAG] %s 单撤 algo 失败 id=%s code=%s msg=%s",
                        symbol, algo_id, e.code, e)
            return False
        except Exception as e:
            log.warning("[CANCEL_DIAG] %s 单撤 algo 异常 id=%s %s",
                        symbol, algo_id, e)
            return False

    def get_open_orders(self, symbol: Optional[str] = None,
                        strict: bool = False) -> List[Dict[str, Any]]:
        """返回普通挂单 + Algo 条件单，字段统一成 type / stopPrice 方便调用方读取。

        strict=True 时 algo 查询失败会抛异常：改单/开仓前的「撤单是否干净」必须
        区分「确实没有挂单」和「查询失败」，否则会把查询失败误判成已撤干净，
        挂出第二张止损单。
        """
        params = {"symbol": symbol.upper()} if symbol else {}
        orders = list(self._request("GET", "/fapi/v1/openOrders", params))
        try:
            algos = self._algo_list(self._request("GET", "/fapi/v1/openAlgoOrders", params))
            # 2026-12-08：[CANCEL_DIAG] strict 模式（改单撤单确认）打印查询到的
            # 完整挂单快照，定位「撤单成功但确认时仍有 STOP_MARKET」的根因。
            if strict and algos:
                log.warning("[CANCEL_DIAG] %s strict查询 algo(%d张): %s",
                            symbol, len(algos),
                            [{k: a.get(k) for k in
                              ("algoId", "orderType", "triggerPrice",
                               "algoStatus", "side", "clientAlgoId")}
                             for a in algos])
            for a in algos:
                orders.append({
                    "type": a.get("orderType"),
                    "stopPrice": a.get("triggerPrice"),
                    "side": a.get("side"),
                    "algoId": a.get("algoId"),
                    "clientAlgoId": a.get("clientAlgoId"),
                    "status": a.get("algoStatus"),
                    "algo": True,
                })
        except BinanceError as e:
            if strict:
                log.warning("[CANCEL_DIAG] %s strict查询 algo 失败 "
                            "code=%s http=%s msg=%s",
                            symbol, e.code, e.http_status, e)
                raise
            log.debug("查询 algo 挂单失败: %s", e)
        return orders

    def get_funding_rate(self, symbol: str) -> Optional[float]:
        """当前资金费率（每 8 小时结算一次，premiumIndex.lastFundingRate）。
        与 get_mark_price 共用 premiumIndex 接口（权重 1），单独取也只 1 权重。
        拿不到返回 None（调用方告警后跳过该过滤，不拒单，避免接口抖动漏单）。
        2026-12-22：以前吞异常返回 0.0，调用方 except 永远不触发 → 失败时
        既不告警也不拦截，静默放行；返回 None 让调用方能明确区分「费率 0%」
        与「读取失败」。
        """
        sym = symbol.upper()
        # 2026-12-26：!markPrice@arr@1s 自带 lastFundingRate，零 REST 权重
        if self.ws_market is not None:
            try:
                fr = self.ws_market.funding_rate(sym)
                if fr is not None:
                    return fr
            except Exception:
                pass
        try:
            data = self._request("GET", "/fapi/v1/premiumIndex",
                                 {"symbol": sym}, signed=False)
            if not isinstance(data, dict) or data.get("lastFundingRate") in (None, ""):
                return None
            return float(data["lastFundingRate"])
        except Exception:
            return None

    def get_mark_price(self, symbol: str, force: bool = False) -> float:
        """标记价，带 3 秒缓存：同一币短时间反复查（开仓+挂单校验）不重复打 API。
        2026-12-26：优先读 WS 的 !markPrice@arr@1s（零 REST 权重），缓存过期
        自动回退 REST。force=True 要求 1.5 秒内新鲜价（移损预检/滑点校验必须
        用最新价，旧价会误判「止损会立即触发」而退到成本保本、白丢 TP 利润），
        WS 不够新鲜就强制走 REST，不读旧缓存。"""
        sym = symbol.upper()
        if self.ws_market is not None:
            try:
                px = self.ws_market.mark_price(sym, max_age=1.5 if force else 3.0)
                if px is not None:
                    return px
            except Exception:
                pass
        now = time.time()
        hit = self._price_cache.get(sym)
        if not force and hit and now - hit[1] < self._price_ttl:
            return hit[0]
        data = self._request("GET", "/fapi/v1/premiumIndex",
                             {"symbol": sym}, signed=False)
        px = float(data["markPrice"])
        self._price_cache[sym] = (px, now)
        return px

    def ping(self) -> bool:
        if self.offline:
            return True
        if self._banned_until > time.time():
            return False
        try:
            r = self.session.get(f"{self.base}/fapi/v1/ping", timeout=self.timeout)
            return r.status_code == 200
        except Exception:
            return False
