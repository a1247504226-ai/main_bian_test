# -*- coding: utf-8 -*-
"""
BTC 趋势策略实盘监测器（选项 B）
================================
规则：
  4h EMA50 > EMA200 且 收盘 > EMA200  -> 做多
  4h EMA50 < EMA200 且 收盘 < EMA200  -> 做空
  其余                                -> 空仓
风控（回测验证）：
  止损 = 8 × ATR(14)（1小时）
  被止损后冷却 60 根 1小时才允许再进场（由 config.json 的 cooldown_bars 控制）
  不设固定止盈（回测证明固定止盈在 2x 杠杆下必然归零）
  趋势失效（EMA 状态反转）-> 平仓

本脚本只做「信号监测 + 邮件推送 + 纸上权益跟踪」，不自动下单。
需要自动下单请自行接交易所 API（脚本里留了 on_signal 钩子）。

依赖：仅 Python 标准库（urllib / smtplib / json），无需 pip install。
"""
import argparse
import datetime
import io
import json
import os
import shutil
import smtplib
import ssl
import subprocess
import sys
import time
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")
LOG_PATH = os.path.join(HERE, "monitor.log")
RECENT_PATH = os.path.join(HERE, "recent_trades.json")
CST = datetime.timezone(datetime.timedelta(hours=8))

# 行情源兜底链：(base, klines 路径, ticker 路径)
#
# [修行情源路径] 每条源的 klines 路径与 ticker 路径必须与该域名的实际接口匹配：
#   * fapi.*  是 U 本位合约域，对应 /fapi/v1/klines、/fapi/v1/ticker/price
#   * api.*   是现货域，  对应 /api/v3/klines、 /api/v3/ticker/price
# 恢复版曾把 "/fapi/v1/klines" 配到 api.binance.com / api1 / api2 这些**现货域**上，
# 实测这些组合全部取不到数据（现货域没有 /fapi 路由）——一整条兜底链是死的。
# 现在按域名的真实接口类型分别配置。
#
# [数据源可配置] 不同的机器网络环境不同，写死顺序会让某些机器完全取不到数：
#   * 新加坡主网服务器：主网合约域直连可达 —— 必须优先用它（真实下单要主网价格）
#   * 国内本机：主网合约域全部超时，实测 data-api.binance.vision 可用
# 因此顺序由配置项 market_source_order 决定，默认 "auto"：
#   auto     = 主网合约优先，其余兜底（本仓库服务器所在地）
#   mainnet  = 只用主网合约域（真实下单最严格）
#   local    = 国内本机用：跳过连不上的主网域，直接走公开镜像
SRC_MAINNET = [
    ("https://fapi.binance.com", "/fapi/v1/klines", "/fapi/v1/ticker/price"),
    ("https://fapi1.binance.com", "/fapi/v1/klines", "/fapi/v1/ticker/price"),
    ("https://fapi2.binance.com", "/fapi/v1/klines", "/fapi/v1/ticker/price"),
]
SRC_MIRROR = [
    ("https://data-api.binance.vision", "/api/v3/klines", "/api/v3/ticker/price"),
]
SRC_TESTNET = [
    ("https://testnet.binancefuture.com", "/fapi/v1/klines", "/fapi/v1/ticker/price"),
]
BINANCE_SOURCES = SRC_MAINNET + SRC_MIRROR + SRC_TESTNET
# 实际取数用到的源（最后一次成功），写进日志与邮件，便于核对「这轮信号是哪个源算的」
LAST_SOURCE = {"host": "", "klines": "", "ticker": ""}


def set_market_source_order(mode):
    """按配置选择行情源顺序。mode: auto / mainnet / local。

    [修本机取不到数] 主网域在本机会各耗 6.5s 超时，写死「主网优先」会让
    35s 取数预算在到达可用镜像前就耗光 —— 本机完全取不到 K 线。
    local 模式直接跳过连不上的主网域。

    auto 的语义是「主网优先，但允许降级」：见 _probe_sources —— 先用短超时
    快速试探主网域，试探不通就用剩余预算走兜底源，而不是把预算耗光。
    """
    mode = str(mode or "auto").strip().lower()
    if mode == "mainnet":
        return SRC_MAINNET
    if mode == "local":
        return SRC_MIRROR + SRC_TESTNET
    return BINANCE_SOURCES


# 探测结果缓存：某个主网域在本机是否可达（进程内缓存 30 分钟）
_PROBE = {"at": 0.0, "alive": set()}


def _resolve_sources(sources):
    """把配置好的源链解析成实际要遍历的顺序。

    auto 模式且链里含主网域时，先做快速探测，把可达的排前面（见 _probe_sources）；
    local 模式链里没有主网域，直接用（探测会白花 9s，故跳过）。
    """
    srcs = list(sources or BINANCE_SOURCES)
    if not any(s[0] in {h for h, _k, _t in SRC_MAINNET} for s in srcs):
        return srcs                       # local：无需探测
    return _probe_sources(srcs)


def _probe_sources(sources):
    """auto 模式：快速探测主网域是否可达，把连不上的剔除。

    [修auto在本机取不到数] 原本 auto = 主网域优先逐个超时（各 6.5s），
    3 个主网域就把 35s 预算耗光，可达的镜像永远轮不到 —— 本机完全取不到数。
    现在先对主网域各做一次 3s 短探测：探测确认连不上的**直接剔除**，
    只保留可达的主网域 + 兜底源（镜像 / 测试网）。
    """
    now = time.time()
    mainnet_hosts = {h for h, _k, _t in SRC_MAINNET}
    if now - _PROBE["at"] > 1800:
        alive = set()
        for host, _k, _t in SRC_MAINNET:
            try:
                d = http_json(f"{host}/fapi/v1/ticker/price?symbol=BTCUSDT",
                              tries=1, timeout=3)
                if isinstance(d, dict) and d.get("price"):
                    alive.add(host)
            except Exception:                       # noqa: BLE001
                continue
        _PROBE["alive"] = alive
        _PROBE["at"] = now
    alive = _PROBE["alive"]
    # 主网域探测通 -> 保留；探测不通 -> 剔除（否则每轮都要白白耗 6.5s 超时）
    # 兜底源（公开镜像 / 测试网）始终保留
    return [s for s in sources
            if s[0] not in mainnet_hosts or s[0] in alive]
MS = {"1h": 3600_000, "4h": 4 * 3600_000, "1d": 86400_000}


# ------------------------------------------------------------------ 工具
def log(msg):
    line = f"[{datetime.datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        with io.open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_cfg():
    if not os.path.exists(CFG_PATH):
        raise SystemExit(f"找不到配置文件 {CFG_PATH}，请先运行 install.bat")
    with io.open(CFG_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_state():
    if os.path.exists(STATE_PATH):
        try:
            with io.open(STATE_PATH, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
    return {"mode": "flat", "entry_price": 0.0, "entry_time": 0,
            "stop_price": 0.0, "cooldown_until": 0, "equity": 0.0,
            "trades": 0, "last_email": 0, "trade_log": []}


def _seed_trade_log():
    """首次运行时用 recent_trades.json（回测最近几笔）作为交易记录种子。"""
    try:
        with io.open(RECENT_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _log_close(s, dir_, entry_px, entry_t, exit_px, exit_t, why, ret_pct):
    """把一笔已平仓交易记入 trade_log（保留最近 20 笔）。"""
    log = s.setdefault("trade_log", [])
    log.append({"dir": dir_, "entry_px": entry_px, "entry_t": entry_t,
                "exit_px": exit_px, "exit_t": exit_t, "why": why, "ret_pct": ret_pct})
    if len(log) > 20:
        del log[:-20]


def _action_tag(s, want):
    """标题用的动作标签：需开空/需开多/需平仓/无需操作·继续持有/无需操作·空仓观望。"""
    mode = s.get("mode", "flat")
    if mode in ("long", "short") and want == mode:
        return "无需操作·继续持有"
    if mode in ("long", "short") and want != mode:
        return "需平仓"
    if mode == "flat" and want == "long":
        return "需开多"
    if mode == "flat" and want == "short":
        return "需开空"
    return "无需操作·空仓观望"


def save_state(s):
    """原子写状态文件；失败时退化为直接写，避免计划任务并发把状态写丢。"""
    data = json.dumps(s, ensure_ascii=False, indent=1)
    tmp = STATE_PATH + ".tmp"
    try:
        with io.open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
        if os.path.exists(tmp):
            os.replace(tmp, STATE_PATH)
        return
    except OSError:
        pass
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
    except OSError:
        pass
    try:
        with io.open(STATE_PATH, "w", encoding="utf-8") as f:
            f.write(data)
    except OSError as e:
        log(f"写入 state.json 失败: {e}")


# ------------------------------------------------------------------ 行情
def _find_curl():
    """跨平台定位 curl：PATH 优先；Windows 再查 System32（部分环境 PATH 不含它）。"""
    p = shutil.which("curl")
    if p:
        return p
    if sys.platform == "win32":
        for c in (r"C:\Windows\System32\curl.exe", r"C:\Windows\SysWOW64\curl.exe"):
            if os.path.exists(c):
                return c
    return None


_CURL = _find_curl()


def http_json(url, tries=3, timeout=10, deadline=None):
    """拉取 URL 并解析 JSON。deadline 传入「绝对截止时间戳」时，超时即跳出，避免无限等待。

    优先用 curl：本机到币安的 DNS 会返回多个 CDN IP，其中部分握手必挂，
    而 urllib 只试第一个（常卡在坏 IP 上直到超时）；curl 自带多 IP 重试，
    实测稳定得多。找不到 curl 时才退回 urllib。
    """
    last = None
    for k in range(tries):
        if deadline is not None and time.time() > deadline:
            break
        if _CURL:
            try:
                p = subprocess.run(
                    [_CURL, "-s", "-S", "--max-time", str(timeout),
                     "-H", "User-Agent: Mozilla/5.0", url],
                    capture_output=True, timeout=timeout + 5)
                out = p.stdout.decode(errors="replace").strip()
                if p.returncode == 0 and out:
                    return json.loads(out)
                last = RuntimeError(p.stderr.decode(errors="replace")[:150] or "curl 空响应")
            except Exception as e:                  # noqa: BLE001
                last = e
        else:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode())
            except Exception as e:                  # noqa: BLE001
                last = e
        time.sleep(0.5 * (k + 1))
    raise last


_SRV_OFFSET = {"ms": 0, "at": 0.0}


def server_now_ms(sources=None):
    """服务器时间（毫秒），缓存 10 分钟。

    [坑37] 本机时钟可能有偏差（实测曾慢 15 秒）。若用本机时间判断 K 线是否收盘，
    刚收盘那根会被误判成"未收盘"而丢弃 → 信号整整晚 1 小时。
    取不到服务器时间时退化为本机时间。

    [修] 原先只试固定的第一条源；现在遍历整条链，第一条不通就试下一条
    （本机连不上主网合约域时仍能校时）。
    """
    now = time.time()
    if now - _SRV_OFFSET["at"] > 600:
        for host, _kpath, _tpath in _resolve_sources(sources):
            try:
                d = http_json(f"{host}/fapi/v1/time", tries=1, timeout=6)
                if isinstance(d, dict) and "serverTime" in d:
                    _SRV_OFFSET["ms"] = int(d["serverTime"]) - int(now * 1000)
                    _SRV_OFFSET["at"] = now
                    break
            except Exception:                       # noqa: BLE001
                continue
    return int(time.time() * 1000) + _SRV_OFFSET["ms"]


def klines(symbol, interval, limit=400, closed_only=True, provider=None,
           _budget=35.0, sources=None):
    """带镜像兜底的 K 线拉取。closed_only=True 时剔除尚未收盘的 K 线（防前视）。

    _budget：本轮拉取的总时间预算（秒）。网络不可达时整体在预算内失败退出，
    让上层重试脚本可以及时重试，而不是卡死数分钟。
    sources：可选的行情源链覆盖（见 set_market_source_order）。
    """
    if provider is not None:
        return provider(symbol, interval, limit, closed_only)
    deadline = time.time() + _budget
    last = None
    src_list = _resolve_sources(sources)
    for host, kpath, _tpath in src_list:
        if time.time() > deadline:
            break
        url = f"{host}{kpath}?symbol={symbol}&interval={interval}&limit={limit}"
        try:
                d = http_json(url, tries=2, deadline=deadline)
                if isinstance(d, list) and d:
                    now_ms = server_now_ms(src_list)     # 用服务器时间，避免本机时钟偏差
                    bars = []
                    for r in d:
                        ct = int(r[6])
                        if closed_only and ct > now_ms:      # 未收盘 -> 丢弃
                            continue
                        bars.append({"t": int(r[0]), "open": float(r[1]), "high": float(r[2]),
                                     "low": float(r[3]), "close": float(r[4]), "v": float(r[5])})
                    if bars:
                        LAST_SOURCE["host"] = host
                        LAST_SOURCE["klines"] = kpath
                        return bars
        except Exception as e:                      # noqa: BLE001
            last = e
    raise RuntimeError(f"拉取 {symbol} {interval} K线失败: {last}")


def last_price(symbol, provider=None, _budget=20.0, sources=None):
    """实时价格（用于止损判断，不用于指标计算）。"""
    if provider is not None:
        return provider(symbol)
    deadline = time.time() + _budget
    last = None
    for host, _kpath, tpath in _resolve_sources(sources):
        if time.time() > deadline:
            break
        try:
            d = http_json(f"{host}{tpath}?symbol={symbol}",
                          tries=2, deadline=deadline)
            LAST_SOURCE["host"] = host
            LAST_SOURCE["ticker"] = tpath
            return float(d["price"])
        except Exception as e:                      # noqa: BLE001
            last = e
    raise RuntimeError(f"拉取 {symbol} 实时价格失败: {last}")


# ------------------------------------------------------------------ 指标
def ema(vals, n):
    if len(vals) < n:
        return [None] * len(vals)
    k = 2.0 / (n + 1)
    s = sum(vals[:n]) / n
    out = [None] * (n - 1) + [s]
    for v in vals[n:]:
        s = v * k + s * (1 - k)
        out.append(s)
    return out


def rsi_wilder(closes, n=14):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    g = l = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        if d >= 0:
            g += d
        else:
            l -= d
    ag, al = g / n, l / n
    out[n] = 100.0 if al == 0 else 100.0 - 100.0 / (1 + ag / al)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + (d if d > 0 else 0.0)) / n
        al = (al * (n - 1) + (-d if d < 0 else 0.0)) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1 + ag / al)
    return out


def atr_wilder(bars, n=14):
    out = [None] * len(bars)
    if len(bars) <= n:
        return out
    trs = [bars[0]["high"] - bars[0]["low"]]
    for i in range(1, len(bars)):
        b, p = bars[i], bars[i - 1]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - p["close"]),
                       abs(b["low"] - p["close"])))
    s = sum(trs[1:n + 1]) / n
    out[n] = s
    for i in range(n + 1, len(bars)):
        s = (s * (n - 1) + trs[i]) / n
        out[i] = s
    return out


# ------------------------------------------------------------------ 邮件
def send_email(cfg, subject, body, html=False):
    e = cfg.get("email", {})
    if not e.get("enabled"):
        log("邮件未启用，跳过推送")
        return False
    # 发件人：兼容 sender / from；收件人：兼容 数组 / 单个字符串
    sender = e.get("sender") or e.get("from") or ""
    to = e.get("to")
    if isinstance(to, (list, tuple)):
        recipients = [str(x).strip() for x in to if str(x).strip()]
    else:
        recipients = [str(to).strip()] if to else []
    pwd = os.environ.get("STRATEGY_EMAIL_PASSWORD") or e.get("password", "")
    if not pwd:
        log("未配置邮箱授权码（config.json 的 email.password 或环境变量 STRATEGY_EMAIL_PASSWORD），跳过推送")
        return False
    if not sender or not recipients:
        log("邮件收发件人配置不完整（sender / to），跳过推送")
        return False
    ctype = "text/html" if html else "text/plain"
    msg = ("From: %s\r\nTo: %s\r\nSubject: %s\r\nContent-Type: %s; "
           "charset=utf-8\r\n\r\n%s" % (sender, ", ".join(recipients), subject, ctype, body))
    server = e.get("server", "smtp.163.com")
    port = int(e.get("port", 465))
    use_ssl = bool(e.get("use_ssl", port == 465))
    tries = int(e.get("max_retries", 3))
    for k in range(tries):
        try:
            if use_ssl:
                ctx = ssl.create_default_context()
                with smtplib.SMTP_SSL(server, port, timeout=25, context=ctx,
                                      local_hostname="localhost") as s:
                    s.login(sender, pwd)
                    s.sendmail(sender, recipients, msg.encode("utf-8"))
            else:
                with smtplib.SMTP(server, port, timeout=25, local_hostname="localhost") as s:
                    s.starttls()
                    s.login(sender, pwd)
                    s.sendmail(sender, recipients, msg.encode("utf-8"))
            log(f"邮件已发送 -> {', '.join(recipients)} : {subject}")
            return True
        except Exception as ex:                     # noqa: BLE001
            log(f"邮件发送失败({k+1}/{tries}): {ex}")
            time.sleep(2.0 * (k + 1))
    return False


def fmt(v, d=2):
    return f"{v:,.{d}f}"


def _today_action(s, want, price, snap, cfg):
    """给出一句话「今日操作」建议。"""
    mode = s.get("mode", "flat")
    st = {"long": "做多", "short": "做空", "flat": "空仓"}
    if mode in ("long", "short") and want == mode:
        return f"继续持有{st[mode]}，止损 {fmt(s.get('stop_price', 0))}"
    if mode in ("long", "short") and want != mode:
        return f"平{st[mode]}（趋势反转），转为{st.get(want, '空仓')}"
    if mode == "flat" and want in ("long", "short"):
        d = 1 if want == "long" else -1
        atr = snap.get("atr") or 0.0
        stop = price - d * float(cfg.get("stop_atr", 8.0)) * atr
        return f"开{st[want]}：入场≈{fmt(price)}，止损≈{fmt(stop)}"
    return "空仓观望，暂无信号"


def _build_email_html(now, price, snap, s, want, lev, eq, events, cfg, gap_h=0.0):
    """把信号整理成 HTML 表格邮件正文。gap_h=距上次成功运行的小时数（用于中断告警）。"""
    def _st(v):
        return {"long": "做多", "short": "做空", "flat": "空仓"}.get(v, v)

    td = "padding:6px 10px;border:1px solid #e3e6e8;"
    th = td + "background:#f0f3f6;font-weight:600;text-align:left;"
    tdr = td + "text-align:right;"
    summary = [
        ("时间（北京时间）", datetime.datetime.fromtimestamp(now / 1000, CST).strftime("%Y-%m-%d %H:%M")),
        ("BTC 价格", f"{fmt(price)} USDT"),
        ("4h EMA50 / EMA200", f"{fmt(snap['ema_fast'])} / {fmt(snap['ema_slow'])}"),
        ("应有状态", _st(want)),
        ("当前持仓", _st(s.get("mode", "flat"))),
        ("杠杆 / 名义", f"{lev:g}x / {fmt(eq * lev)} USDT"),
        ("纸上权益（从1000U滚仓）",
         f"起始 {fmt(float(cfg.get('initial_equity', 1000)))}U → 当前 {fmt(eq)}U（{eq / float(cfg.get('initial_equity', 1000)):.2f}x）"),
        ("行情源", LAST_SOURCE.get("host") or "未知"),
    ]
    if s.get("mode") in ("long", "short") and s.get("entry_price"):
        _et = (datetime.datetime.fromtimestamp(s.get("entry_time", 0) / 1000, CST).strftime("%m-%d %H:%M")
               if s.get("entry_time") else "—")
        summary.append((f"持仓入场（{_st(s['mode'])}）", f"{fmt(s['entry_price'])}　{_et} 建仓"))
        _d = 1 if s["mode"] == "long" else -1
        _upnl_pct = _d * (price / s["entry_price"] - 1) * lev * 100
        _upnl_usdt = eq * _d * (price / s["entry_price"] - 1) * lev
        summary.append(("浮动盈亏（持有中）", f"{_upnl_pct:+.2f}%　{_upnl_usdt:+,.2f} U"))
    if s.get("stop_price"):
        summary.append(("止损价", f"{fmt(s['stop_price'])}（距现价 {abs(price / s['stop_price'] - 1) * 100:.2f}%）"))
    elif s.get("mode", "flat") == "flat" and want in ("long", "short") and snap.get("atr"):
        # 空仓但有信号：直接给出「若按此方向开仓」的入场价与止损价
        _d = 1 if want == "long" else -1
        _stop = price - _d * float(cfg.get("stop_atr", 8.0)) * snap["atr"]
        summary.append((f"待开仓（{_st(want)}）", f"入场≈{fmt(price)}，止损≈{fmt(_stop)}"))
    if s.get("cooldown_until", 0) > now:
        left = (s["cooldown_until"] - now) / MS[snap["st_iv"]]
        summary.append(("冷却中", f"还剩 {left:.0f} 根 {snap['st_iv']}"))
    sum_html = "".join(
        f"<tr><td style='{th}'>{k}</td><td style='{td}'>{v}</td></tr>" for k, v in summary)

    # 中断告警：距上次成功运行超过 2 小时 -> 顶部黄条提示（漏跑会让止损失真）
    alert_html = ""
    if gap_h >= 2.0:
        _lr = (datetime.datetime.fromtimestamp(s.get("last_run", 0), CST).strftime("%m-%d %H:%M")
               if s.get("last_run") else "未知")
        alert_html = (
            "<div style='background:#fff3cd;border-left:4px solid #d39e00;padding:8px 12px;"
            "margin-bottom:12px;font-size:13px;color:#7a5c00'>"
            f"<b>⚠️ 监测中断约 {gap_h:.0f} 小时</b>（上次成功运行 {_lr}）——"
            "期间可能漏掉止损或开平仓信号，持仓与权益可能已与实际不符，请留意。</div>")

    ev_rows = ""
    for kind, m, px, ret, e in events:
        if kind == "ENTER":
            act, ret_txt = "开仓", "—"
        elif kind == "STOP":
            act, ret_txt = "止损平仓", f"{ret * 100:+.2f}%"
        else:
            act, ret_txt = "趋势失效平仓", f"{ret * 100:+.2f}%"
        color = "#c0392b" if (kind == "ENTER" or ret >= 0) else "#1e8449"
        ev_rows += (f"<tr><td style='{td}'>{act}</td><td style='{td}'>{_st(m)}</td>"
                    f"<td style='{tdr}'>{fmt(px)}</td>"
                    f"<td style='{tdr};color:{color}'>{ret_txt}</td>"
                    f"<td style='{tdr}'>{fmt(e)}</td></tr>")

    # 最近 3 笔交易（trade_log 末 3 笔，倒序）
    log = s.get("trade_log") or []
    recent_html = ""
    if log:
        rrows = ""
        for t in list(reversed(log[-3:])):
            d = "多" if t.get("dir") in ("long", 1) else "空"
            rp = float(t.get("ret_pct", 0.0))
            rc = "#c0392b" if rp >= 0 else "#1e8449"
            et = datetime.datetime.fromtimestamp(t["entry_t"] / 1000, CST).strftime("%m-%d %H:%M") if t.get("entry_t") else "—"
            xt = datetime.datetime.fromtimestamp(t["exit_t"] / 1000, CST).strftime("%m-%d %H:%M") if t.get("exit_t") else "—"
            rrows += (f"<tr><td style='{td}'>{d}</td><td style='{td}'>{et}</td>"
                      f"<td style='{tdr}'>{fmt(t.get('entry_px', 0))}</td>"
                      f"<td style='{td}'>{xt}</td><td style='{tdr}'>{fmt(t.get('exit_px', 0))}</td>"
                      f"<td style='{td}'>{t.get('why', '')}</td>"
                      f"<td style='{tdr};color:{rc}'>{rp:+.2f}%</td></tr>")
        recent_html = (
            "<h4 style='margin:10px 0 6px'>最近 3 笔交易</h4>"
            "<table style='border-collapse:collapse;font-size:13px'>"
            f"<tr><th style='{th}'>方向</th><th style='{th}'>入场时间</th>"
            f"<th style='{th};text-align:right'>入场价</th>"
            f"<th style='{th}'>出场时间</th><th style='{th};text-align:right'>出场价</th>"
            f"<th style='{th}'>原因</th><th style='{th};text-align:right'>收益</th></tr>{rrows}</table>")

    # 只有本轮真的发生了动作（开仓/止损/趋势失效）才显示「本次动作」，否则整节不出现
    if events:
        ev_html = (
            "<h4 style='margin:10px 0 6px'>本次动作</h4>"
            "<table style='border-collapse:collapse;font-size:13px'>"
            f"<tr><th style='{th}'>动作</th><th style='{th}'>方向</th>"
            f"<th style='{th};text-align:right'>成交价</th>"
            f"<th style='{th};text-align:right'>本笔收益</th>"
            f"<th style='{th};text-align:right'>权益(U)</th></tr>{ev_rows}</table>")
    else:
        ev_html = ""

    return (
        "<div style=\"font-family:'Microsoft YaHei',Arial,sans-serif;color:#222;font-size:13px\">"
        f"<h3 style='margin:0 0 10px'>BTC 趋势策略 · 信号通知（{lev:g}x 合约）</h3>"
        f"<div style='background:#eef7ff;border-left:4px solid #0b5fff;padding:8px 12px;margin-bottom:12px;font-size:14px'><b>今日操作：</b>{_today_action(s, want, price, snap, cfg)}</div>"
        f"{alert_html}"
        f"<table style='border-collapse:collapse;font-size:13px;margin-bottom:14px'>{sum_html}</table>"
        f"{recent_html}"
        f"{ev_html}"
        "<p style='color:#888;font-size:12px;margin-top:12px'>"
        "纸上权益从 1000U 起、按本机实时信号滚仓（与历史回测的 2410x 终值无关，那是另一套历史序列）。"
        "仅为策略信号，不构成投资建议；实际仓位请自行决定。</p></div>")


# ------------------------------------------------------------------ 主逻辑
def snapshot(cfg, provider=None, price_provider=None):
    """取数 + 算指标 + 判定应有状态。"""
    sym = cfg.get("symbol", "BTCUSDT")
    st_iv, ft_iv = cfg.get("signal_timeframe", "1h"), cfg.get("filter_timeframe", "4h")
    # 按配置选择行情源顺序（auto / mainnet / local），见 set_market_source_order。
    srcs = set_market_source_order(cfg.get("market_source_order", "auto"))
    # 注意：EMA(n) 的种子是前 n 根的 SMA，K 线取太少会让种子点不同、
    # 残留误差污染 EMA 值。EMA200 至少取 1000 根（残留误差约 0.03%）。
    st = klines(sym, st_iv, 300, provider=provider, sources=srcs)
    ft = klines(sym, ft_iv, 1000, provider=provider, sources=srcs)
    c = [b["close"] for b in ft]
    ef = ema(c, int(cfg.get("ema_fast", 50)))
    es = ema(c, int(cfg.get("ema_slow", 200)))
    a = atr_wilder(st, 14)
    last_ft, last_st = ft[-1], st[-1]
    efv, esv = ef[-1], es[-1]
    # 与回测引擎一致：引擎要求最后一根已收盘 4h K 线的下标 >= ema_slow+1，
    # 即已收盘根数 >= ema_slow+2。少一根就会提前一个 4h 周期入场。
    if efv is None or esv is None or len(ft) < int(cfg.get("ema_slow", 200)) + 2:
        raise RuntimeError("4h EMA 预热未完成，请稍后再试")
    up = (efv > esv) and (last_ft["close"] > esv)
    dn = (efv < esv) and (last_ft["close"] < esv)
    want = "long" if up else ("short" if dn else "flat")
    # 实时价格单独取（未收盘价不影响 EMA/ATR 判定，只用于止损监控）
    try:
        px = last_price(sym, price_provider, sources=srcs)
    except Exception:                               # noqa: BLE001
        px = last_st["close"]
    # 当前这根 1h K 线（未收盘）的高低点：用于盘中止损判断，避免只按收盘价漏掉插针
    bar_hi, bar_lo = last_st["high"], last_st["low"]
    # 正在形成那根的开盘价：跳空止损要用它，不能用已收盘那根的开盘价（否则会取错 K 线）
    bar_open = last_st["open"]
    try:
        live1h = klines(sym, st_iv, 2, closed_only=False, provider=provider, sources=srcs)
        if live1h and live1h[-1]["t"] >= last_st["t"]:
            bar_hi = max(bar_hi, live1h[-1]["high"])
            bar_lo = min(bar_lo, live1h[-1]["low"])
            bar_open = live1h[-1]["open"]
    except Exception:                               # noqa: BLE001
        pass
    return {
        "st": st, "ft": ft, "want": want, "atr": a[-1],
        "price": px, "bar_high": bar_hi, "bar_low": bar_lo,
        "ema_fast": efv, "ema_slow": esv,
        "bar_t": last_st["t"], "st_iv": st_iv,
        "last_closed_open": last_st["open"], "bar_open": bar_open,
    }


def equity_of(cfg, s):
    """纸上权益：按名义=权益×杠杆 复利跟踪。"""
    return float(s.get("equity") or cfg.get("initial_equity", 1000))


def step(cfg, force_email=False, provider=None, price_provider=None):
    s = load_state()
    # 距上次成功运行的小时数：必须在 save_state 更新 last_run 之前算，供邮件中断告警用
    gap_h = (time.time() - s["last_run"]) / 3600.0 if s.get("last_run") else 0.0
    if not s.get("equity"):
        s["equity"] = float(cfg.get("initial_equity", 1000))
    if not s.get("trade_log"):
        s["trade_log"] = _seed_trade_log()
    sym = cfg.get("symbol", "BTCUSDT")
    st_iv = cfg.get("signal_timeframe", "1h")

    # ---- 每日定时邮件：到达 daily_email_hour 点（默认 8 点，任务在 :02 跑）时，
    #      无论有没有信号都发一封「今日操作」；last_daily 保证一天只发一次 ----
    # [坑31] 必须显式用 UTC+8，不能依赖服务器本地时区。
    # Linux 服务器默认多为 UTC：若用 now() 无时区，"每日 8 点邮件"会跑到北京时间 16 点，
    # 冷却期、日期判断也会跟着错 —— 属于"下错时机"。
    _now_local = datetime.datetime.now(CST)
    _daily_hour = int(cfg.get("daily_email_hour", 8))
    _today = _now_local.strftime("%Y-%m-%d")
    # 补发窗口：过了 daily_email_hour 就允许发，直到「当天真的发成功」为止。
    # 08:02 那轮若失败（电脑没开 / SMTP 超时 / 任务没触发），09:02 及之后会自动补发，
    # 不会像旧逻辑那样因为 hour!=8 就整天静默。
    _email_on = bool(cfg.get("email", {}).get("enabled"))
    is_daily = _email_on and (_now_local.hour >= _daily_hour) and (s.get("last_daily") != _today)

    # ---- 快速路径：没有新收盘的 1h K 线、且当前空仓/无待执行动作 -> 直接返回 ----
    # 这样即使计划任务每 1~2 分钟跑一次，也只在「小时线收盘后」才真正干活，
    # 不会浪费请求；有持仓时仍然每轮检查止损。
    if not force_email and not is_daily and provider is None:
        try:
            probe = klines(sym, st_iv, 2, provider=provider,
                           sources=set_market_source_order(
                               cfg.get("market_source_order", "auto")))
            last_closed = probe[-1]["t"]
        except Exception as ex:                     # noqa: BLE001
            log(f"轻量探测失败，按完整流程重试：{ex}")
            last_closed = None
        if last_closed is not None:
            have_pos = s.get("mode") in ("long", "short")
            # 有持仓 -> 必须每轮检查止损；空仓 -> 只在新的 4h 收盘后才重新判定信号
            ft_ms = MS[cfg.get("filter_timeframe", "4h")]
            new_filter_bar = (last_closed // ft_ms) != (s.get("last_filter_bar", 0) // ft_ms) \
                if s.get("last_filter_bar") else True
            need = have_pos or new_filter_bar or s.get("pending")
            if not need:
                # [修心跳误报] 快速跳过**也要刷新心跳并落盘**。
                # 本轮轻量探测成功 = 定时任务确实在跑、网络可达，这本身就是
                # 「没中断」的证据。之前跳过时不更新 last_run，而空仓时完整流程
                # 每 4h（一个新的 4h 收盘）才跑一次，于是每日 08:02 邮件算出的
                # gap_h ≈ 4h > 2h → 每次都误报「⚠️ 监测中断约 4 小时」。
                # 中断告警的语义是「定时任务没在跑」，不是「这轮没交易动作」。
                s["last_run"] = int(time.time())
                save_state(s)
                log(f"本轮跳过（无新信号、无持仓）：持仓 {s.get('mode', 'flat')}，"
                    f"等待下次触发")
                # 跳过（非失败）：返回带标记的 snap，避免上层重试脚本误判
                return s, {"skipped": True, "want": s.get("mode", "flat"),
                           "price": s.get("last_price", 0.0),
                           "ema_fast": 0.0, "ema_slow": 0.0,
                           "bar_t": last_closed, "st_iv": st_iv,
                           "bar_high": 0.0, "bar_low": 0.0, "atr": 0.0}, []
            if have_pos or new_filter_bar:
                s["last_bar_t"] = last_closed
            if new_filter_bar:
                s["last_filter_bar"] = last_closed

    try:
        snap = snapshot(cfg, provider=provider, price_provider=price_provider)
    except Exception as ex:                         # noqa: BLE001
        # 取数失败或预热未完成：本轮跳过，保持原状态，等下一轮
        log(f"本轮跳过：{ex}")
        return s, None, []
    price, want = snap["price"], snap["want"]
    now = snap["bar_t"]
    lev = float(cfg.get("leverage", 2.0))
    cost = 2.0 * (float(cfg.get("fee", 0.0005)) + float(cfg.get("slip", 0.0003)))
    slip = float(cfg.get("slip", 0.0003))
    sl_mult = float(cfg.get("stop_atr", 8.0))
    cd_bars = int(cfg.get("cooldown_bars", 60))   # 与 config.json / 优化口径一致
    cd_ms = cd_bars * MS[snap["st_iv"]]
    mode = s.get("mode", "flat")
    eq = equity_of(cfg, s)
    events = []

    # ---- 0) 执行上一轮挂起的动作（次根开盘成交，与回测引擎一致） ----
    pend = s.get("pending")
    if pend and now > s.get("pending_bar", 0):
        px = snap["st"][-1]["open"]
        if pend == "exit":
            d = 1 if mode == "long" else -1
            ret = d * (px / s["entry_price"] - 1.0) * lev - cost * lev
            eq *= (1 + ret)
            events.append(("TREND", mode, px, ret, eq))
            _log_close(s, mode, s.get("entry_price", 0.0), s.get("entry_time", 0),
                       px, now, "趋势失效", ret * 100)
            s.update({"mode": "flat", "entry_price": 0.0, "stop_price": 0.0,
                      "cooldown_until": now + cd_ms})
            mode = "flat"
        elif pend in ("long", "short"):
            d = 1 if pend == "long" else -1
            fill = px * (1 + slip) if pend == "long" else px * (1 - slip)
            # 止损从「未加滑点的价格」起算，与引擎 stop_px = open - d*sl*ATR 一致
            s.update({"mode": pend, "entry_price": fill,
                      "stop_price": px - d * sl_mult * s.get("pending_atr", 0.0),
                      "entry_time": now})
            events.append(("ENTER", pend, fill, 0.0, eq))
            mode = pend
        s.pop("pending", None)
        s.pop("pending_bar", None)
        s.pop("pending_atr", None)

    # ---- 1) 持仓中：盘中止损（用当前 K 线高低点 + 实时价） ----
    if mode in ("long", "short"):
        d = 1 if mode == "long" else -1
        stop = s.get("stop_price", 0.0)
        adverse = snap.get("bar_low") if mode == "long" else snap.get("bar_high")
        hit_stop = (adverse <= stop) if mode == "long" else (adverse >= stop)
        hit_stop = hit_stop or ((price <= stop) if mode == "long" else (price >= stop))
        if hit_stop:
            # 跳空优先：若「刚收盘那根」或「正在形成那根」的开盘价已越过止损，
            # 按该开盘价成交（与引擎逐根 K 线判定一致）。取最坏（对持仓最不利）的成交价。
            cand = [stop]
            for ob in (snap.get("last_closed_open"), snap.get("bar_open")):
                if ob is None:
                    continue
                if (mode == "long" and ob <= stop) or (mode == "short" and ob >= stop):
                    cand.append(ob)
            fill = min(cand) if mode == "long" else max(cand)
            ret = d * (fill / s["entry_price"] - 1.0) * lev - cost * lev
            eq *= (1 + ret)
            events.append(("STOP", mode, fill, ret, eq))
            _log_close(s, mode, s.get("entry_price", 0.0), s.get("entry_time", 0),
                       fill, now, "止损", ret * 100)
            s.update({"mode": "flat", "cooldown_until": now + cd_ms,
                      "entry_price": 0.0, "stop_price": 0.0})
            mode = "flat"
        elif want != mode and not s.get("pending"):
            # 趋势失效：本轮收盘只记录，下一轮开盘才成交（与回测引擎一致）
            s["pending"] = "exit"
            s["pending_bar"] = now

    # ---- 2) 空仓：状态匹配且不在冷却 -> 挂起进场，下一轮开盘成交 ----
    if mode == "flat" and not events and not s.get("pending") \
            and want in ("long", "short") and now >= s.get("cooldown_until", 0):
        if snap["atr"] and snap["atr"] > 0:
            s["pending"] = want
            s["pending_bar"] = now
            s["pending_atr"] = snap["atr"]

    s["equity"] = eq
    s["trades"] = int(s.get("trades", 0)) + sum(1 for e in events if e[0] == "ENTER")
    s["last_run"] = int(time.time())
    s["last_price"] = price
    save_state(s)
    # 心跳日志：每轮都写一行，便于确认计划任务确实跑过
    # [可审计] 一并记录本轮实际用的行情源 —— 实盘必须确认信号来自主网，
    # 万一悄悄降级到测试网/现货镜像，止损价会算在略有偏差的价格上。
    src = LAST_SOURCE.get("host") or "未知"
    log(f"本轮完成：应有状态 {want}，当前持仓 {s['mode']}，价格 {fmt(price)}，"
        f"权益 {fmt(eq)} USDT" + (f"，发生 {len(events)} 个事件" if events else "")
        + f"，行情源 {src}")

    # ---- 3) 推送（HTML 表格邮件；每日 8 点起、当天未发成功则补发） ----
    sent_daily = False
    if events or force_email or is_daily:
        lev_txt = f"{lev:g}x 合约"
        if is_daily:
            subj = f"BTC策略·今日操作（{lev_txt}）：{_action_tag(s, want)}"
        elif events:
            subj = f"BTC策略信号（{lev_txt}）：" + "；".join(
                {"ENTER": "开仓", "STOP": "止损", "TREND": "趋势失效平仓"}[e[0]] for e in events)
        else:
            subj = f"BTC策略信号（{lev_txt}）：状态播报"
        html_body = _build_email_html(now, price, snap, s, want, lev, eq, events, cfg, gap_h)
        sent_daily = send_email(cfg, subj, html_body, html=True)
    # 只有「每日邮件真的发出去了」才标记当天已发；发失败就不标记，下一轮继续补发
    if is_daily and sent_daily:
        s["last_daily"] = _today
        save_state(s)
    return s, snap, events


def main():
    ap = argparse.ArgumentParser(description="BTC 趋势策略实盘监测器")
    ap.add_argument("--once", action="store_true", help="只跑一次后退出")
    ap.add_argument("--loop", action="store_true", help="常驻循环（配合 Windows 计划任务）")
    ap.add_argument("--interval", type=int, default=300, help="循环间隔秒，默认 300")
    ap.add_argument("--test-email", action="store_true", help="发送一封测试邮件")
    ap.add_argument("--status", action="store_true", help="只打印当前状态，不动作")
    args = ap.parse_args()

    cfg = load_cfg()

    if args.test_email:
        lev_txt = f"{float(cfg.get('leverage', 2.0)):g}x 合约"
        ok = send_email(cfg, f"BTC策略监测器 测试邮件（{lev_txt}）",
                        "如果你收到这封邮件，说明邮件推送配置正确。\n"
                        f"发送时间 {datetime.datetime.now(CST):%Y-%m-%d %H:%M:%S} CST")
        raise SystemExit(0 if ok else 1)

    if args.status:
        s, snap, _ = None, None, None
        try:
            snap = snapshot(cfg)
        except Exception as ex:                     # noqa: BLE001
            log(f"取数失败: {ex}")
            raise SystemExit(1)
        st = load_state()
        print(f"BTC 价格      {fmt(snap['price'])}")
        print(f"4h EMA50      {fmt(snap['ema_fast'])}")
        print(f"4h EMA200     {fmt(snap['ema_slow'])}")
        print(f"应有状态      {snap['want']}")
        print(f"当前持仓      {st.get('mode','flat')}")
        print(f"纸上权益      {fmt(equity_of(cfg, st))} USDT")
        raise SystemExit(0)

    if args.once:
        # 单次运行：取数失败返回退出码 2，供上层重试脚本判断
        try:
            _, snap, _ = step(cfg)
        except Exception as ex:                     # noqa: BLE001
            log(f"本轮执行出错: {ex}")
            raise SystemExit(2)
        raise SystemExit(0 if snap is not None else 2)

    if args.loop:
        log("进入常驻监测循环")
        while True:
            try:
                step(cfg)
            except Exception as ex:                 # noqa: BLE001
                log(f"本轮执行出错: {ex}")
            time.sleep(max(30, args.interval))
    else:
        # [坑56] 旧代码这里与 --loop 分支完全重复，等于不带参数也会静默起一个
        # 常驻进程（与 argparse 帮助「--loop 常驻循环」矛盾，也容易误启动）。
        # 改为打印用法并退出，把单次交给 --once、常驻交给 --loop。
        ap.print_help()
        raise SystemExit(0)


if __name__ == "__main__":
    main()
