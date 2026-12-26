#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
真实账户周报（两个 bot 账户的真实余额 + 真实成交流水）
============================================================
口径（2026-12-20 用户确认）：
  - 不再用固定的 100u 起点做账本复利；按两个 bot 账户的【真实余额】算。
  - 数据来自币安 U 本位合约 API（VPS 直连，key 绑了 VPS 出口 IP）：
      /fapi/v2/balance      账户钱包余额 / 可用 / 未实现
      /fapi/v1/income       已实现盈亏 + 手续费 + 资金费（按周分桶）
      /fapi/v2/positionRisk 当前持仓
  - 两个账户分开显示，各自：周末钱包余额、本周已实现盈亏、当前持仓、可用余额。
  - 涨红跌绿（中国习惯）。

部署：在 VPS 上由 systemd timer 每周日 20:00 自动跑并发送邮件。
用法：
  python3 live_weekly_report.py                 # 预览（不发）
  python3 live_weekly_report.py --send          # 发送
  python3 live_weekly_report.py --week 2026-W51 # 指定周
  python3 live_weekly_report.py --proxy http://127.0.0.1:7897  # 走代理（本机调试用）
"""
import argparse, hashlib, hmac, json, os, smtplib, ssl, sys, time
from datetime import date, datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.header import Header
from email.utils import formataddr
from urllib.parse import urlencode
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError

MAINNET = "https://fapi.binance.com"

# 两个账户：名字 + .env.bot 路径（VPS 上）
BOTS = [
    ("频道1 · 傲冠社区", r"/home/botuser/bot_ch1/.env.bot"),
    ("频道2 · 砸鍋賣鐵", r"/home/botuser/bot_ch2/.env.bot"),
]


def resolve_bots(env_dir):
    """env_dir 指定时，用 <env_dir>/telegram下单3X/.env.bot 与 telegram2下单3X/.env.bot"""
    if not env_dir:
        return BOTS
    return [
        ("频道1 · 傲冠社区", os.path.join(env_dir, "telegram下单3X", ".env.bot")),
        ("频道2 · 砸鍋賣鐵", os.path.join(env_dir, "telegram2下单3X", ".env.bot")),
    ]

PNL_TYPES = ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE")


# ---------------------------------------------------------------- 工具
def read_env(path):
    d = {}
    if not os.path.exists(path):
        return d
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip().strip('"').strip("'")
    return d


def pick_key(env):
    k = env.get("BINANCE_MAINNET_API_KEY") or env.get("BINANCE_API_KEY") or ""
    s = env.get("BINANCE_MAINNET_API_SECRET") or env.get("BINANCE_API_SECRET") or ""
    return k, s


def make_opener(proxy):
    if proxy:
        return build_opener(ProxyHandler({"http": proxy, "https": proxy}))
    return build_opener()


def iso_week_range(week_key):
    """2026-W51 -> (周一, 周日)"""
    y, w = week_key.split("-W")
    monday = date.fromisocalendar(int(y), int(w), 1)
    return monday, monday + timedelta(days=6)


def current_week(today):
    y, w, _ = today.isocalendar()
    return f"{y}-W{w:02d}"


# ---------------------------------------------------------------- 币安
# 共享权重账本：与 bot_ch1 / bot_ch2 的 binance_futures.SharedWeightBook 完全同协议。
# 两 bot 同机同出口 IP，币安 REQUEST_WEIGHT 按 IP 每分钟 2400 共享；
# 周报脚本也走同一出口，必须一起读账本、一起记账，否则会与两 bot 抢权重。
WEIGHT_LIMIT_1M = 2400
WEIGHT_SOFT_LIMIT = 1800          # 留 600 余量给突发，绝不硬撞 429/418
_ENDPOINT_WEIGHT = {
    "/fapi/v1/time": 1,
    "/fapi/v2/balance": 5,
    "/fapi/v2/positionRisk": 5,
    "/fapi/v1/income": 5,
}


class SharedWeightBook:
    """跨进程共享权重账本：<path>.d/<pid>.jsonl，每行 [时间戳, 权重]。"""

    def __init__(self, path=None):
        self.path = (path or os.environ.get("BINANCE_WEIGHT_BOOK", "").strip()
                     or "/home/botuser/.binance_weight_book.json")
        self.d = self.path + ".d"
        self.me = os.path.join(self.d, f"{os.getpid()}.jsonl")
        try:
            os.makedirs(self.d, exist_ok=True)
        except Exception:
            pass

    def read(self, now, window=60):
        total = 0
        try:
            for fn in os.listdir(self.d):
                if not fn.endswith(".jsonl"):
                    continue
                p = os.path.join(self.d, fn)
                if p == self.me:
                    continue   # 与两 bot 对齐：只清理其他进程文件，不删自己
                try:
                    # 与两 bot 的 binance_futures.SharedWeightBook 对齐：
                    # 清理超过 5 分钟的旧进程文件（窗口只有 60 秒），避免堆积
                    if now - os.path.getmtime(p) > 300:
                        try:
                            os.remove(p)
                        except OSError:
                            pass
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
                                continue
                except Exception:
                    continue
        except Exception:
            pass
        return total

    def append(self, now, weight):
        try:
            with open(self.me, "a", encoding="utf-8") as f:
                f.write(json.dumps([now, weight]) + "\n")
        except Exception:
            pass

    def gate(self, weight, timeout=180, srv_weight=0, srv_at=0.0):
        """发请求前等共享权重回落到软上限以下；超时则报错跳过，绝不硬撞限流。

        srv_weight 是币安 X-MBX-USED-WEIGHT-1M 按【整个出口 IP】报的真实值，
        与两 bot 的 _w_wait 一致，取 max(本地账本, 服务端头)——
        这样即便 btc_strategy 等未入账本的脚本刷高权重，也能看见并退让。
        快照超过 60 秒视为过期（窗口已滚走），不再参与决策。
        """
        deadline = time.time() + timeout
        waited = 0
        while True:
            now = time.time()
            srv = srv_weight if (srv_weight and now - srv_at < 60) else 0
            used = max(self.read(now), srv)
            if used + weight <= WEIGHT_SOFT_LIMIT:
                return
            if now >= deadline:
                raise RuntimeError(
                    f"共享权重持续超软上限（{used}/{WEIGHT_SOFT_LIMIT}，已等 {waited}s），"
                    "本账户周报跳过，避免撞 IP 限流")
            time.sleep(2)
            waited += 2


class Binance:
    def __init__(self, key, secret, opener):
        self.key, self.secret, self.opener = key, secret, opener
        self.offset = 0
        self.wb = SharedWeightBook()
        self._srv_weight = 0
        self._srv_at = 0.0
        try:
            srv = self.get("/fapi/v1/time", signed=False)["serverTime"]
            self.offset = srv - int(time.time() * 1000)
        except Exception:
            pass

    def get(self, path, params=None, signed=True):
        w = _ENDPOINT_WEIGHT.get(path, 5)   # 未知端点保守按 5 计
        # 服务端权重头是上次请求的快照，超过 60 秒视为过期（窗口已滚走）
        self.wb.gate(w, srv_weight=self._srv_weight, srv_at=self._srv_at)
        p = dict(params or {})
        if signed:
            p["timestamp"] = int(time.time() * 1000) + self.offset
            p["recvWindow"] = 10000
        q = urlencode(p)
        url = MAINNET + path + ("?" + q if q else "")
        headers = {"X-MBX-APIKEY": self.key} if signed else {}
        if signed:
            sig = hmac.new(self.secret.encode(), q.encode(), hashlib.sha256).hexdigest()
            url += "&signature=" + sig
        req = Request(url, headers=headers)
        with self.opener.open(req, timeout=20) as r:
            try:
                self._srv_weight = int(r.headers.get("X-MBX-USED-WEIGHT-1M", "0") or 0)
                self._srv_at = time.time()
            except Exception:
                self._srv_weight = 0
            data = json.load(r)
        self.wb.append(time.time(), w)
        if self._srv_weight >= WEIGHT_LIMIT_1M * 0.8:
            time.sleep(2)   # 服务端权重已高，额外退避，给两 bot 让路
        return data

    def balance(self):
        rows = self.get("/fapi/v2/balance")
        u = next((x for x in rows if x.get("asset") == "USDT"), None)
        if not u:
            return {"wallet": 0.0, "available": 0.0, "unrealized": 0.0}
        return {
            "wallet": float(u["balance"]),
            "available": float(u["availableBalance"]),
            "unrealized": float(u["crossUnPnl"]),
        }

    def income(self, start_ms, end_ms):
        params = {"startTime": int(start_ms), "endTime": int(end_ms), "limit": 1000}
        rows = []
        seen = set()
        while True:
            page = self.get("/fapi/v1/income", params)
            if not page:
                break
            for r in page:
                # [修复] 同毫秒可能多条流水，startTime=last+1 会漏；
                # 改含边界 startTime=last，并按全字段 key 去重。
                key = (r.get("time"), r.get("incomeType"), r.get("symbol"),
                       r.get("income"), r.get("tradeId"))
                if key in seen:
                    continue
                seen.add(key)
                rows.append(r)
            if len(page) < 1000:
                break
            last = int(page[-1].get("time", 0))
            if not last or last <= int(params["startTime"]):
                break
            params["startTime"] = last   # 含边界，靠 seen 去重
            if len(rows) > 20000:        # 硬上限，防异常无限翻页
                break
        # 只保留盈亏相关类型，按币种/类型汇总
        pnl_by_symbol, total = {}, 0.0
        by_type = {"REALIZED_PNL": 0.0, "COMMISSION": 0.0, "FUNDING_FEE": 0.0}
        by_day = {}
        for r in rows:
            typ = r.get("incomeType")
            if typ not in PNL_TYPES:
                continue
            v = float(r.get("income", 0))
            total += v
            by_type[typ] = by_type.get(typ, 0.0) + v
            sym = r.get("symbol", "-")
            pnl_by_symbol[sym] = pnl_by_symbol.get(sym, 0.0) + v
            d = datetime.fromtimestamp(r["time"] / 1000, timezone.utc).strftime("%Y-%m-%d")
            by_day[d] = by_day.get(d, 0.0) + v
        return {
            "total": round(total, 4),
            "by_type": {k: round(v, 4) for k, v in by_type.items()},
            "by_symbol": {k: round(v, 4) for k, v in sorted(pnl_by_symbol.items(),
                                                            key=lambda x: -abs(x[1]))},
            "by_day": {k: round(v, 4) for k, v in sorted(by_day.items())},
            "count": len(rows),
        }

    def positions(self):
        rows = self.get("/fapi/v2/positionRisk")
        out = []
        for p in rows:
            amt = float(p.get("positionAmt", 0))
            if abs(amt) < 1e-12:
                continue
            out.append({
                "symbol": p["symbol"],
                "side": "多" if amt > 0 else "空",
                "amt": abs(amt),
                "entry": float(p["entryPrice"]),
                "mark": float(p["markPrice"]),
                "unrealized": float(p["unRealizedProfit"]),
                "leverage": int(p.get("leverage", 0)),
            })
        return out


# ---------------------------------------------------------------- 报告
def color(v):
    """涨红跌绿"""
    return "#d9001b" if v > 0 else ("#009944" if v < 0 else "#666")


def fmt(v, dec=2):
    return f"{v:+,.{dec}f}" if v else f"{v:.{dec}f}"


def build_html(week, monday, sunday, accounts, generated):
    total_wallet = sum(a["balance"]["wallet"] for a in accounts if a.get("ok"))
    total_pnl = sum(a["income"]["total"] for a in accounts if a.get("ok"))
    total_unreal = sum(a["balance"]["unrealized"] for a in accounts if a.get("ok"))

    parts = []
    parts.append(f"""<div style="font-family:-apple-system,'Segoe UI',Arial,sans-serif;max-width:720px;margin:auto;color:#222">
<h2 style="margin:0 0 6px">真实账户周报 · {week}</h2>
<div style="color:#888;font-size:13px">{monday} ~ {sunday} · 生成于 {generated}</div>
<div style="border:1px solid #e5e5e5;border-radius:8px;padding:14px 16px;margin:14px 0;background:#fafafa">
<div style="font-size:13px;color:#666">两账户合计</div>
<div style="font-size:24px;font-weight:700;margin-top:4px">钱包 {total_wallet:,.2f} U</div>
<div style="margin-top:6px;font-size:14px">
本周已实现 <b style="color:{color(total_pnl)}">{fmt(total_pnl)} U</b> ·
当前未实现 <b style="color:{color(total_unreal)}">{fmt(total_unreal)} U</b></div>
</div>""")

    for a in accounts:
        if not a.get("ok"):
            parts.append(f"""<div style="border:1px solid #f0c0c0;background:#fff5f5;border-radius:8px;padding:14px 16px;margin:12px 0">
<b>{a['name']}</b> · <span style="color:#c00">读取失败：{a.get('error','未知')}</span></div>""")
            continue
        b = a["balance"]
        inc = a["income"]
        poss = a["positions"]
        pos_rows = ""
        for p in poss:
            pos_rows += (f"<tr><td>{p['symbol']}</td><td>{p['side']} {p['leverage']}x</td>"
                         f"<td>{p['entry']:.6g}</td><td>{p['mark']:.6g}</td>"
                         f"<td style='color:{color(p['unrealized'])}'>{fmt(p['unrealized'])}</td></tr>")
        if not pos_rows:
            pos_rows = "<tr><td colspan='5' style='color:#999;text-align:center'>当前无持仓</td></tr>"
        sym_rows = ""
        for sym, v in list(inc["by_symbol"].items())[:8]:
            sym_rows += f"<li>{sym}: <b style='color:{color(v)}'>{fmt(v)}</b></li>"
        parts.append(f"""<div style="border:1px solid #e5e5e5;border-radius:8px;padding:14px 16px;margin:12px 0">
<div style="font-size:16px;font-weight:700">{a['name']} <span style="font-size:12px;color:#999;font-weight:400">key {a.get('key_prefix','')}</span></div>
<div style="display:flex;gap:18px;margin-top:10px;flex-wrap:wrap">
  <div><div style="font-size:12px;color:#888">钱包余额</div><div style="font-size:18px;font-weight:700">{b['wallet']:,.2f} U</div></div>
  <div><div style="font-size:12px;color:#888">可用</div><div style="font-size:18px">{b['available']:,.2f} U</div></div>
  <div><div style="font-size:12px;color:#888">本周已实现</div><div style="font-size:18px;font-weight:700;color:{color(inc['total'])}">{fmt(inc['total'])} U</div></div>
  <div><div style="font-size:12px;color:#888">未实现</div><div style="font-size:18px;color:{color(b['unrealized'])}">{fmt(b['unrealized'])} U</div></div>
</div>
<div style="font-size:12px;color:#999;margin-top:8px">
明细：已实现 {fmt(inc['by_type']['REALIZED_PNL'])} · 手续费 {fmt(inc['by_type']['COMMISSION'])} · 资金费 {fmt(inc['by_type']['FUNDING_FEE'])} · 流水 {inc['count']} 条</div>
<div style="margin-top:10px;font-size:13px;font-weight:600">本周各币盈亏</div>
<ul style="margin:6px 0 10px;padding-left:20px;font-size:13px">{sym_rows or '<li style="color:#999">无</li>'}</ul>
<table style="width:100%;border-collapse:collapse;font-size:12px">
<thead><tr style="background:#f5f5f5;color:#666"><th style="padding:6px;text-align:left">币种</th><th>方向/杠杆</th><th>开仓价</th><th>标记价</th><th>未实现</th></tr></thead>
<tbody>{pos_rows}</tbody></table>
</div>""")

    parts.append("""<div style="color:#aaa;font-size:11px;margin-top:16px;border-top:1px solid #eee;padding-top:10px">
数据源：币安 U 本位合约 API（账户余额 / 已实现盈亏含手续费和资金费 / 当前持仓）。<br>
两个账户独立统计；本周已实现 = 已实现盈亏 + 手续费 + 资金费。涨红跌绿。</div></div>""")
    return "".join(parts)


def build_text(week, monday, sunday, accounts):
    lines = [f"真实账户周报 {week}（{monday}~{sunday}）", "=" * 40]
    tw = sum(a["balance"]["wallet"] for a in accounts if a.get("ok"))
    tp = sum(a["income"]["total"] for a in accounts if a.get("ok"))
    lines.append(f"两账户合计：钱包 {tw:,.2f}U · 本周已实现 {fmt(tp)}U")
    for a in accounts:
        lines.append("")
        if not a.get("ok"):
            lines.append(f"[{a['name']}] 失败：{a.get('error')}")
            continue
        b, inc = a["balance"], a["income"]
        lines.append(f"[{a['name']}] 钱包 {b['wallet']:,.2f}U · 可用 {b['available']:,.2f}U · "
                     f"本周已实现 {fmt(inc['total'])}U · 未实现 {fmt(b['unrealized'])}U")
        lines.append(f"  明细：已实现{fmt(inc['by_type']['REALIZED_PNL'])} 手续费{fmt(inc['by_type']['COMMISSION'])} 资金费{fmt(inc['by_type']['FUNDING_FEE'])}")
        if a["positions"]:
            for p in a["positions"]:
                lines.append(f"  持仓 {p['symbol']} {p['side']} {p['leverage']}x 未实现{fmt(p['unrealized'])}")
        else:
            lines.append("  当前无持仓")
    return "\n".join(lines)


# ---------------------------------------------------------------- 邮件
def load_smtp(env_path):
    keys = ("SMTP_SERVER", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_TO")
    env = read_env(env_path)
    return {k: env.get(k) for k in keys}


def send_mail(cfg, subject, html, text):
    if not all(cfg.get(k) for k in ("SMTP_SERVER", "SMTP_USER", "SMTP_PASSWORD", "SMTP_TO")):
        raise RuntimeError("SMTP 配置不完整")
    port = int(cfg.get("SMTP_PORT") or 465)
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = formataddr((str(Header("真实账户周报", "utf-8")), cfg["SMTP_USER"]))
    msg["To"] = cfg["SMTP_TO"]
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    lh = "localhost"  # 中文主机名会导致 EHLO UnicodeEncodeError
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(cfg["SMTP_SERVER"], port, local_hostname=lh, timeout=30, context=ctx) as s:
            s.login(cfg["SMTP_USER"], cfg["SMTP_PASSWORD"])
            s.sendmail(cfg["SMTP_USER"], [cfg["SMTP_TO"]], msg.as_string())
    else:
        with smtplib.SMTP(cfg["SMTP_SERVER"], port, local_hostname=lh, timeout=30) as s:
            s.starttls(context=ctx)
            s.login(cfg["SMTP_USER"], cfg["SMTP_PASSWORD"])
            s.sendmail(cfg["SMTP_USER"], [cfg["SMTP_TO"]], msg.as_string())


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="真实账户周报（两账户真实余额）")
    ap.add_argument("--week", default=None, help="ISO 周，如 2026-W51；默认本周")
    ap.add_argument("--proxy", default="", help="代理地址；默认直连（VPS 用直连）")
    ap.add_argument("--env", default=None, help="读 SMTP 配置的 .env.bot 路径")
    ap.add_argument("--env-dir", default=None,
                    help="bot 目录父路径（含 telegram下单3X / telegram2下单3X），本机调试用")
    ap.add_argument("--send", action="store_true", help="发送邮件")
    ap.add_argument("--json-out", default=None, help="把原始数据写成本地 json（调试）")
    args = ap.parse_args()

    # [修复] 用北京时间算 ISO 周：cron 周日20:00=北京时间；
    # 机器关机后 systemd Persistent 补跑可能延到周一，UTC 会把周报错算成上一周
    today = datetime.now(timezone(timedelta(hours=8))).date()
    week = args.week or current_week(today)
    monday, sunday = iso_week_range(week)
    start_ms = int(datetime(monday.year, monday.month, monday.day, tzinfo=timezone.utc).timestamp() * 1000)
    end_ms = int((datetime(sunday.year, sunday.month, sunday.day, tzinfo=timezone.utc) + timedelta(days=1)).timestamp() * 1000) - 1

    bots = resolve_bots(args.env_dir)
    smtp_env = args.env or bots[0][1]
    opener = make_opener(args.proxy)
    accounts = []
    for name, env_path in bots:
        env = read_env(env_path)
        key, secret = pick_key(env)
        a = {"name": name, "env": env_path, "key_prefix": (key[:4] + "***") if key else ""}
        if not key or not secret:
            a["ok"] = False
            a["error"] = "env 里没有 API key/secret"
            accounts.append(a)
            continue
        try:
            cli = Binance(key, secret, opener)
            a["ok"] = True
            a["balance"] = cli.balance()
            a["income"] = cli.income(start_ms, end_ms)
            a["positions"] = cli.positions()
        except HTTPError as e:
            a["ok"] = False
            a["error"] = f"HTTP {e.code}: {e.read().decode()[:150]}"
        except Exception as e:
            a["ok"] = False
            a["error"] = str(e)
        accounts.append(a)

    generated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    html = build_html(week, monday, sunday, accounts, generated)
    text = build_text(week, monday, sunday, accounts)

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({"week": week, "generated": generated, "accounts": accounts},
                      f, ensure_ascii=False, indent=2)

    print(text)
    print()
    if args.send:
        cfg = load_smtp(smtp_env)
        tw = sum(a["balance"]["wallet"] for a in accounts if a.get("ok"))
        tp = sum(a["income"]["total"] for a in accounts if a.get("ok"))
        subject = f"【真实账户周报 {week}】两账户钱包 {tw:,.1f}U · 本周已实现 {tp:+.2f}U"
        send_mail(cfg, subject, html, text)
        print(f"✅ 邮件已发送至 {cfg['SMTP_TO']}")
    else:
        print("（预览，未发送；加 --send 发送）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
