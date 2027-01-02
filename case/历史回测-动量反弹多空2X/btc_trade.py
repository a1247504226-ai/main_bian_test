# -*- coding: utf-8 -*-
"""
BTC 策略 · 币安实盘下单与仓位调整
==================================

这个脚本只做一件事：**把账户里的真实仓位对齐到策略目标仓位**。
它不产生信号、不发明参数，信号和敞口全部来自 btc_monitor.py（与回测同一套）。


默认状态：关闭
--------------
配置 monitor_config.json 里 `binance.enabled` 默认是 **false**。
只要它是 false，无论加什么命令行参数，都只打印计划、绝不下单。

要真正开启，必须**同时**满足 5 个条件（缺一个都只演练）：

    ① binance.enabled          = true
    ② binance.api_key/secret   已填
    ③ 命令行显式加 --live
    ④ 没有别的进程正在下单（机器级锁）
    ⑤ 账户读取成功、余额足够


用法
----
    python btc_trade.py                演练：算出「该做什么」并打印，不下单
    python btc_trade.py --status       只读：查账户余额 / 持仓 / 目标仓位
    python btc_trade.py --live         真实下单（还需 enabled=true + 填 key）
    python btc_trade.py --live --force 忽略「本日线已执行过」的提示（对账仍会做）
    python btc_trade.py --testnet      强制连测试网（覆盖配置）
    python btc_trade.py --live --testnet  在测试网真实下单（建议先这样练手）

双击 `一键下单.bat` 等价于 `--live`；双击 `查看账户.bat` 等价于 `--status`。


为什么是「对账」而不是「按信号下单」
------------------------------------
市价单可能因为网络中断、余额不足、精度错误只成交一半。如果脚本记一个
「今天下过了」就跳过，账户就会长期偏离策略而没人发现。

所以每次运行都做一次**目标 vs 实际**的核对：

    目标 = 信号方向 × 账户权益 × 敞口
    实际 = 现货 BTC + 合约持仓
    差异超过容忍度（默认 2% 名义）才下单

这样重复运行是安全的（已对齐 → 无需操作），失败一半也能自动补齐。


下单落盘
--------
    trade_log.csv     每一笔真实成交一行（时间/日线/动作/数量/价格/订单号/结果）
    trade_state.json  最近一次运行快照（权益、目标、动作、结果）
    exchange_rules.json  交易所精度规则缓存（24 小时）


安全设计
--------
· 精度不硬编码：下单前从 exchangeInfo 读 stepSize / minQty / minNotional，
  按交易所规则向下取整，避免 -1013 / -4164 这类「精度错误」拒单。
· 现货账户与 U 本位合约账户的 USDT 是**两个独立账户**，开空前自动从现货划到合约、
  买现货前自动从合约划回现货（/sapi/v1/asset/transfer），否则会出现「有钱却下不了单」。
· 现货买入受 USDT 余额约束：账户权益里含合约浮盈，那部分钱不能拿来买现货，
  所以买入量会截断到「实际可用 USDT」并明确提示。
· 空头开仓受可用保证金约束，1× 逐仓会占满保证金 → 自动按 short_size_factor 缩量。
· 每次只执行一轮「平反向腿 → 建目标腿」，最多 3 轮收敛，不会无限下单。
· 任何异常立即停止并落盘，不会带着半个仓位继续操作。
"""

import csv
import hashlib
import hmac
import json
import math
import os
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, ROUND_DOWN

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import btc_strategy as E                      # 数据 / 指标 / 引擎常量
import btc_monitor as M                       # 信号 / 敞口 / 配置 / 日志（唯一来源）

TRADE_LOG = os.path.join(HERE, "trade_log.csv")
TRADE_RUN_LOG = os.path.join(HERE, "trade_run.log")   # 完整运行过程（给人看）
TRADE_STATE = os.path.join(HERE, "trade_state.json")
RULES_CACHE = os.path.join(HERE, "exchange_rules.json")
ALERT_STATE = os.path.join(HERE, "trade_alert_state.json")   # 告警邮件去重记录

# Algo 条件单的非活跃状态：还挂在 openAlgoOrders 里但已不提供保护（止损单/--status 共用）
DEAD_ALGO = {"PENDING_CANCEL", "REJECTED", "FINISHED", "TRIGGERED",
             "EXPIRED", "CANCELED", "CANCELLED"}

# 测试网现货接口 401 之后，本次运行内不再重复请求（省配额，避免触发 IP 封禁）
_SPOT_FAILED = {"v": False}

LOCK_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                        "BTC_Strategy")
LOCK_PATH = os.path.join(LOCK_DIR, "trade.lock")
LOCK_STALE_SEC = 900          # 锁超过 15 分钟视为陈旧（进程被强杀）

LOG_HEADER = ["时间", "日线日期", "信号", "动作", "市场", "方向",
              "数量", "参考价", "名义USDT", "订单号", "状态", "说明"]


# ==============================================================================
# 0. 工具
# ==============================================================================
def fmt_qty(qty, step):
    """按交易所 stepSize 向下取整，返回不带科学计数法的字符串。"""
    d = Decimal(str(step))
    v = (Decimal(str(qty)) / d).to_integral_value(rounding=ROUND_DOWN) * d
    s = format(v, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s else "0"


def to_float(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def finite_float(x, default=0.0, label=""):
    """
    像 to_float，但额外挡住 NaN / Inf —— 它们会被 float() 正常接受，
    却在后续计算里变成「权益 NaN 穿透闸门」「持仓 NaN 被当空仓撤止损」。
    交易所 API 偶发返回 NaN/空字符串时，绝不能当普通数字用。
    返回 (值, 是否异常)：异常时调用方应停止，而不是拿默认值继续算仓位。
    """
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default, True
    if v != v or v in (float("inf"), float("-inf")):
        return default, True
    return v, False


def _num(x):
    """紧凑数字：去掉无意义的尾零（0.0001 -> '0.0001'，100.0 -> '100'）。
    别用 %.3f —— 测试网合约 stepSize 是 0.0001，会被显示成 0.000，看着像 0。"""
    try:
        s = ("%.8f" % float(x)).rstrip("0").rstrip(".")
        return s if s else "0"
    except (TypeError, ValueError):
        return str(x)


def qty_problem(qty, price, rule, cfg_min=20.0, reduce_only=False):
    """
    这个数量到底能不能下单？返回 (是否有问题, 原因)。

    三个必须同时满足的门槛（缺一个都会被交易所拒单）：
      ① 按 stepSize 向下取整后不能是 0   —— 否则订单里是 quantity=0，直接报错
      ② 不能小于 minQty                 —— -1013
      ③ 名义金额不能小于 minNotional    —— -4164 / -1013
         ⚠ reduceOnly 单（平仓/减仓）豁免第 ③ 条：币安 -4164 原文写明
           "unless you choose reduce only"。若平仓也卡 minNotional，小仓位
           （如 90 USDT < 100 USDT）会永远平不掉、卡在账户里。

    ⚠ 这里最容易踩的坑：BTCUSDT 合约 stepSize=0.001（≈83 USDT），
    而配置里的 min_notional_usdt 只有 20。如果只按 20 判断，
    「减仓 30 USDT」会被放行 → 取整后变成 0 → 下单失败。
    所以必须先把数量取整、再拿取整后的数量去算名义。
    """
    s = fmt_qty(qty, rule["step"])
    if s in ("", "0", "0.0"):
        return True, "按 stepSize %s 取整后为 0" % rule["step"]
    q = float(s)
    if q < rule["min_qty"] - 1e-12:
        return True, "低于最小下单量 %s" % rule["min_qty"]
    if not reduce_only:
        need = max(rule["min_notional"], cfg_min)
        if q * price < need - 1e-9:
            return True, "名义 %.2f USDT 低于最小 %.2f USDT" % (q * price, need)
    return False, ""


class TradeLockBusy(RuntimeError):
    """另一个下单进程正持有机器级锁 —— 绝不能并发下单（会变成双倍仓位）。"""

    def __init__(self, owner):
        super().__init__("另一个下单进程正在运行（%s）" % owner)
        self.owner = owner


def claim_lock():
    """原子抢锁，防止「定时任务 + 手动双击」并发下双倍单。"""
    try:
        os.makedirs(LOCK_DIR, exist_ok=True)
    except Exception:
        pass
    try:
        if os.path.exists(LOCK_PATH):
            age = time.time() - os.path.getmtime(LOCK_PATH)
            if age > LOCK_STALE_SEC:
                # 安全接管僵尸锁：直接 remove 有 TOCTOU（两个进程同时判过期，
                # A 删完建新锁后被 B 的 remove 删掉 → 双方都抢到 = 并发下单）。
                if not M._takeover_stale(LOCK_PATH, LOCK_STALE_SEC):
                    return False, "另一进程正在接管僵尸锁"
            else:
                with open(LOCK_PATH, encoding="utf-8") as f:
                    owner = f.read().strip()
                return False, owner or "未知进程"
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("pid=%d at=%s" % (os.getpid(), M.fdt()))
        return True, ""
    except FileExistsError:
        return False, "另一进程刚刚抢到锁"
    except Exception as e:
        return False, "抢锁失败：%s" % e


def release_lock():
    """
    只删「自己创建的」锁。

    ⚠ 不能无条件删：如果本进程跑超过 LOCK_STALE_SEC 被判成僵尸锁、另一个进程
      接管了它，本进程结束时若无条件删文件，就会把**别人的锁**删掉 ——
      于是第三个进程能进来，和第二个并发下单 = 双倍仓位。
    """
    try:
        if not os.path.exists(LOCK_PATH):
            return
        with open(LOCK_PATH, encoding="utf-8") as f:
            content = f.read()
        if ("pid=%d " % os.getpid()) in content or content.startswith("pid=%d " % os.getpid()):
            os.remove(LOCK_PATH)
    except Exception:
        pass


def load_trade_state():
    if not os.path.exists(TRADE_STATE):
        return {}
    try:
        with open(TRADE_STATE, encoding="utf-8-sig") as f:
            d = json.load(f)
        # 合法 JSON 但顶层不是对象（如 [] / "x" / 123）→ 下游 .get() 会崩在动作生成前。
        # 按损坏处理、当空状态（安全方向：当天不下单，靠对账自愈）。
        if not isinstance(d, dict):
            M.log("  ⚠ trade_state.json 顶层不是对象（%s）→ 按空状态处理" % type(d).__name__)
            return {}
        return d
    except Exception:
        return {}


def save_trade_state(st):
    """原子写，避免写一半被强杀留下半个 JSON（下次读不出来会丢 last_live_bar）。"""
    try:
        # tmp 名带 pid：手动 --status/预览 与定时进程并发时不会互踩同一个 .tmp 文件
        tmp = "%s.%d.tmp" % (TRADE_STATE, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(tmp, TRADE_STATE)
    except Exception as e:
        M.log("      ⚠ 写 trade_state.json 失败：%s" % e)


def fut_step_size(bnc):
    """合约 stepSize（读缓存规则；失败回退 1e-12）。模块级，供 _execute 与 --status 共用。"""
    try:
        return max(to_float(bnc.rules("futures").get("step"), 0.00001), 1e-12)
    except Exception:
        return 1e-12


def owned_pos_matches(owned, snap, step):
    """
    真实仓位是否与脚本建档相符（方向 + 数量 + 成本价都在容差内）。

    owned 为空、或真实仓位已归零 → False。
    策略持仓期间不调仓（resize_on_drift=false），正常持有的仓位数量/成本价恒定，
    所以一旦被手动加/减/反手，这里就会判「不符」→ 入口守卫只报警、不介入。
    """
    if not owned or not isinstance(owned, dict):
        return False
    real = snap.get("fut_amt") or 0.0
    step = max(to_float(step), 1e-12)
    if abs(real) <= step * 0.5:
        return False
    o_amt = to_float(owned.get("amt"))
    if not o_amt or (real > 0) != (o_amt > 0):
        return False
    # 数量：允许 1 个 step 或 2% 漂移（资金费不改变持仓数量）
    if abs(real - o_amt) > max(step, abs(o_amt) * 0.02):
        return False
    o_entry = to_float(owned.get("entry"))
    r_entry = to_float(snap.get("fut_entry"))
    if o_entry > 0 and r_entry > 0 and abs(r_entry / o_entry - 1.0) > 0.005:
        return False
    return True


def make_owned_pos(snap, bar_date):
    """生成建档记录（只在「开仓成功 + 止损挂妥」后调用）。"""
    amt = snap["fut_amt"]
    return {"amt": amt,
            "entry": snap.get("fut_entry") or 0.0,
            "dir": 1 if amt > 0 else (-1 if amt < 0 else 0),
            "bar_date": bar_date, "at": M.fdt(),
            "ts": int(time.time() * 1000)}


def _owned_ts_ms(owned):
    """建档时间（epoch 毫秒，无时区歧义）；兼容旧档只有字符串 at 的情况。"""
    ts = to_float((owned or {}).get("ts"))
    if ts > 0:
        return ts
    s = str((owned or {}).get("at") or "")[:19]
    try:
        import datetime as _dt
        dt = _dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
        return int(time.mktime(dt.timetuple()) * 1000)
    except Exception:
        return int(time.time() * 1000) - 86400000


def fut_external_close_evidence(bnc, owned, cfg):
    """
    真实已空仓、但脚本建档还在时：查交易所历史，判断是不是「止损条件单触发 / 强平」
    导致的平仓，而不是用户手动平仓。返回 (是否外部止损/强平, 证据说明列表)。

    为什么必须查：币安 closePosition 条件单触发后会把空头市价买回平光，仓位同样变成 0。
    若只看「仓位为 0 + 建档非空」就判手动平仓，会把策略自己的止损单当成用户手动平仓，
    既漏掉 stop_reentry="immediate" 的重进，又白白报警误导用户。
    只在这个罕见分支调用（正常持仓日一次都不跑），不增加日常 API 权重。
    """
    o_amt = to_float((owned or {}).get("amt"))
    odir = 1 if o_amt > 0 else (-1 if o_amt < 0 else int(to_float(owned.get("dir"))))
    if not odir:
        return False, []
    close_side = "SELL" if odir > 0 else "BUY"
    t0 = _owned_ts_ms(owned) - 120000      # 建档前 2 分钟容差（时钟/落盘延迟）
    since_q = _owned_ts_ms(owned) - 3600000
    found, notes = [], []
    # ① Algo 条件单历史（2025-12 迁移后的主路径）：allAlgoOrders。
    #    触发后 algoStatus 为 TRIGGERING/TRIGGERED/FINISHED，并带 actualOrderId（撮合侧子订单号）。
    #    注意 REJECTED / CANCELED 不算 —— 那代表没成交，若仓位为 0 则不是这张单平的。
    try:
        arows = bnc._request("GET", bnc.fut, "/fapi/v1/allAlgoOrders",
                             {"symbol": bnc.symbol, "startTime": int(since_q),
                              "limit": 100}, signed=True)
        if isinstance(arows, list):
            for o in arows:
                _st = str(o.get("algoStatus") or "").upper()
                _aid = str(o.get("actualOrderId") or "")
                if (str(o.get("orderType") or o.get("type") or "") in ("STOP_MARKET", "STOP")
                        and str(o.get("side") or "").upper() == close_side
                        and (_st in ("TRIGGERING", "TRIGGERED", "FINISHED") or _aid not in ("", "0", "None"))
                        and to_float(o.get("triggerTime") or o.get("updateTime")) >= t0):
                    _ms = to_float(o.get("triggerTime") or o.get("updateTime"))
                    found.append("止损条件单 #%s 已触发（algoStatus=%s，子订单 %s，%s）"
                                 % (o.get("algoId") or o.get("orderId"), _st or "—", _aid or "—",
                                    M.fdt(_ms) if _ms else "时间未知"))
                    break
    except Exception as e:
        notes.append("查 allAlgoOrders 失败（继续查 allOrders）：%s" % e)
    # ② 旧接口兼容路径：若环境退回普通 /order 挂的 STOP_MARKET，触发后在 allOrders 为 FILLED
    if not found:
        try:
            rows = bnc._request("GET", bnc.fut, "/fapi/v1/allOrders",
                                {"symbol": bnc.symbol, "startTime": int(since_q),
                                 "limit": 100}, signed=True)
            if isinstance(rows, list):
                for o in rows:
                    if (str(o.get("type")) in ("STOP_MARKET", "STOP")
                            and str(o.get("status") or "").upper() == "FILLED"
                            and str(o.get("side") or "").upper() == close_side
                            and to_float(o.get("updateTime") or o.get("time")) >= t0):
                        _ms = to_float(o.get("updateTime") or o.get("time"))
                        found.append("止损条件单 #%s 已触发成交（%s）"
                                     % (o.get("orderId"), M.fdt(_ms) if _ms else "时间未知"))
                        break
        except Exception as e:
            notes.append("查 allOrders 失败（不影响其他判据）：%s" % e)
    # ③ 强平记录（多头无止损，若被强平也属于外部风控平仓而非手动平仓）。字段按容错读取。
    if not found:
        try:
            frows = bnc._request("GET", bnc.fut, "/fapi/v1/allForceOrders",
                                 {"symbol": bnc.symbol, "startTime": int(since_q),
                                  "limit": 50}, signed=True)
            if isinstance(frows, list):
                for o in frows:
                    _s = str(o.get("side") or "").upper()
                    _t = to_float(o.get("time") or o.get("updateTime"))
                    if (_s in ("", close_side)) and (_t <= 0 or _t >= t0):
                        found.append("检测到强平单 #%s（强制平仓，非手动平仓）"
                                     % (o.get("orderId") or o.get("clientOrderId") or "?"))
                        break
        except Exception as e:
            notes.append("查 allForceOrders 失败（可忽略）：%s" % e)
    return bool(found), (found + notes)


def append_trade_log(rows):
    """追加成交记录。首次创建时写表头（utf-8-sig，Excel 直接打开不乱码）。"""
    if not rows:
        return
    # 按「文件不存在或大小为 0」判断要不要写表头。只看 exists() 的话，
    # 文件存在但为 0 字节（上次 open 后崩溃 / 用户清空保存）时不会写表头，
    # 之后所有行都少一行表头、列错位。
    try:
        new = (not os.path.exists(TRADE_LOG)) or os.path.getsize(TRADE_LOG) == 0
    except OSError:
        new = True
    try:
        with open(TRADE_LOG, "a", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(LOG_HEADER)
            for r in rows:
                w.writerow(r)
    except Exception as e:
        M.log("      ⚠ 写 trade_log.csv 失败：%s" % e)


ALERT_COOLDOWN_SEC = 6 * 3600      # 同一类失败 6 小时内只发一封，避免脚本重跑刷屏


def send_trade_alert(cfg, kind, title, lines, bar_date="", level="error"):
    """
    下单 / 止损单 / 平仓 失败时单独推一封告警邮件。

    设计原则：
      · **绝不因为发信失败而中断主流程** —— 告警是附加能力，不能变成新的故障点。
      · 同一类失败（kind）+ 同一根日线，6 小时内只发一封，避免反复重跑刷屏。
      · email.enabled=false / 配置不全 → 静默跳过，只在控制台留一行。

    kind：order_fail（下单/平仓失败）、stop_fail（止损单没就位）、
          stop_triggered（止损价被击穿、已市价平仓）
    返回是否真的发出去了。
    """
    try:
        em = (cfg or {}).get("email") or {}
        if not em.get("enabled"):
            M.log("      （email.enabled=false，告警只写日志不发邮件）")
            return False

        now = time.time()
        # ⚠ sig 必须带环境：测试网跑出的同类失败不能压掉主网真实失败的告警。
        _env = "test" if M.strict_bool((cfg.get("binance") or {}).get("use_testnet", True),
                                       "binance.use_testnet", default=True) else "live"
        sig = "%s|%s|%s" % (_env, kind, bar_date or "")
        st = {}
        try:
            with open(ALERT_STATE, encoding="utf-8-sig") as f:
                st = json.load(f)
            if not isinstance(st, dict):
                st = {}
        except Exception:
            st = {}
        sent = st.get("sent")
        if not isinstance(sent, dict):
            sent = {}
        last = to_float(sent.get(sig), 0.0)
        if last and now - last < ALERT_COOLDOWN_SEC:
            M.log("      （同类告警 6 小时内已发过，本次不重复发邮件）")
            return False

        color = "#d93025" if level == "error" else "#e8710a"
        rows = "".join(
            '<tr><td style="padding:7px 10px;border-bottom:1px solid #eee;'
            'font-size:13px;line-height:1.7">%s</td></tr>' % x for x in lines)
        html = (
            '<div style="font-family:-apple-system,Segoe UI,Microsoft YaHei,sans-serif;'
            'max-width:680px;margin:0 auto;padding:16px">'
            '<div style="border-left:4px solid %s;padding:10px 14px;background:#fafafa">'
            '<div style="font-size:16px;font-weight:700;color:%s">%s</div>'
            '<div style="font-size:12px;color:#888;margin-top:5px">%s · 日线 %s</div></div>'
            '<table style="width:100%%;border-collapse:collapse;margin-top:12px">%s</table>'
            '<div style="font-size:12px;color:#888;margin-top:16px;line-height:1.8">'
            '这条邮件由下单程序自动发出，说明本次执行**没有完全成功**。<br>'
            '仓位可能处于「未完全对齐 / 无止损保护」的状态，请到币安核对后再决定是否手动处理。<br>'
            '同类告警 6 小时内只发一次。</div></div>'
            % (color, color, title, M.fdt(), bar_date or "—", rows))
        ok, msg = M.send_mail(cfg, "[BTC策略·告警] %s" % title, html)
        M.log("      %s 告警邮件：%s" % ("✔" if ok else "✘", msg))
        if ok:
            sent[sig] = now
            # 只保留最近 30 条，避免这个文件无限增长
            if len(sent) > 30:
                # 用 to_float 做排序键：手工改坏/混类型时 sorted 会抛 TypeError，
                # 一旦抛错整封告警返回 False 且不落状态 → 下次重复发信。
                for k in sorted(sent, key=lambda x: to_float(sent.get(x), 0.0))[:len(sent) - 30]:
                    sent.pop(k, None)
            st["sent"] = sent
            st["last_alert"] = M.fdt()
            try:
                tmp = ALERT_STATE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(st, f, ensure_ascii=False, indent=2)
                os.replace(tmp, ALERT_STATE)
            except Exception:
                pass
        return ok
    except Exception as e:
        # 告警本身出错绝不能影响主流程
        M.log("      ⚠ 告警邮件发送失败：%s" % e)
        return False


def dump_run_log():
    """
    把本次运行的控制台内容追加到 trade_run.log。

    为什么不能只靠 trade_log.csv：csv 只记「最终执行了什么动作」，
    而对账过程、账户快照、为什么跳过某个动作、为什么某轮没收敛 —— 这些
    判断依据全在控制台里，出了问题只看 csv 根本查不出原因。

    两个文件分工：
      · trade_run.log  → 给人看，完整过程（排查问题用）
      · trade_log.csv  → 给 Excel / 程序看，一行一个动作（对账用）
    """
    buf = getattr(M, "LOG_BUF", None)
    if not buf:
        return
    try:
        # 长期每天跑会一直变长：超过 5MB 就只保留最近 2000 行，避免无限膨胀。
        if os.path.exists(TRADE_RUN_LOG) and os.path.getsize(TRADE_RUN_LOG) > 5 * 1024 * 1024:
            with open(TRADE_RUN_LOG, encoding="utf-8", errors="replace") as f:
                tail = f.readlines()[-2000:]
            with open(TRADE_RUN_LOG, "w", encoding="utf-8") as f:
                f.write("（超过 5MB，已截断，只保留最近 2000 行）\n")
                f.writelines(tail)
        with open(TRADE_RUN_LOG, "a", encoding="utf-8") as f:
            f.write("\n### 运行时间：%s\n" % M.fdt())
            f.write("\n".join(str(x) for x in buf) + "\n")
    except Exception:
        pass


# ==============================================================================
# 1. 币安客户端（只读 + 下单 + 精度规则）
# ==============================================================================
def _is_missing_endpoint(msg):
    """判断「这个接口在当前环境不存在」，用于 Algo Order 的新老兼容降级。

    币安对不存在的路径可能返回 HTTP 404、code -404、-1102（参数不认识），
    也可能是 -5000（Path invalid）。这些都不该让整个下单流程崩掉。
    """
    m = str(msg)
    return ("HTTP 404" in m or "-404" in m or "-1102" in m
            or "Path" in m and "invalid" in m)


class Binance:
    """极简币安 REST 客户端，只用标准库（HMAC-SHA256 签名）。"""

    def __init__(self, cfg, testnet=None):
        b = cfg["binance"]
        # ⚠ 用 strict_bool：bool("false")==True 会连错环境；
        #   且缺省必须是「测试网」——漏配 use_testnet 时绝不能静默连到主网真下单。
        if testnet is None:
            self.testnet = M.strict_bool(b.get("use_testnet", True),
                                         "binance.use_testnet", default=True)
        else:
            self.testnet = bool(testnet)
        self.spot = b["testnet_spot_base"] if self.testnet else b["spot_base"]
        self.fut = b["testnet_futures_base"] if self.testnet else b["futures_base"]
        self.key = (b.get("api_key") or "").strip()
        self.secret = (b.get("api_secret") or "").strip()
        self.symbol = str(b["symbol"]).strip().upper()
        # 本策略只做 USDT 本位（BTCUSDT 这种）。
        # ⚠ 用 replace("USDT","") 有隐患：填了 BTCUSDC 或 BTCUSDT_251226 时
        #   replace 不生效 / 截错，base 会变成错的资产名 → 查余额拿到 0 →
        #   目标仓位静默算成 0（或者按错的资产算）。宁可这里直接拒绝。
        if not self.symbol.endswith("USDT") or len(self.symbol) <= 4:
            raise RuntimeError(
                "binance.symbol 必须是 USDT 本位交易对（形如 BTCUSDT），当前是 %r。"
                "本策略只支持 USDT 计价的合约，请改正后再跑。" % self.symbol)
        self.base = self.symbol[:-4]
        # 代理：留空 = 不走代理（默认，和行情下载保持一致）；
        # 需要科学上网才能连币安的机器上填 http://127.0.0.1:7890
        proxy = (b.get("proxy") or "").strip()
        if proxy:
            self.opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        else:
            self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._offset = None            # 本机时钟与币安服务器的毫秒偏移（懒加载）

    def has_keys(self):
        return bool(self.key and self.secret)

    def endpoint_label(self):
        return "测试网 (testnet)" if self.testnet else "实盘 (mainnet)"

    def sync_time(self):
        """校准本机时钟偏移。

        本机时钟只要快/慢超过 recvWindow（5 秒），所有签名请求都会报
        **-1021 Timestamp for this request is outside of the recvWindow**，
        表现是「明明 key 没错却全部失败」。电教室/老机器的时钟常年没校准，
        所以这里主动跟服务器对一次时间，用偏移量修正 timestamp。
        """
        # 交易域名优先（返回的就是撮合用的时间），但它在本机常年不通；
        # 补一个行情域名 data-api.binance.vision 作备选 —— 它跟 K 线同一个源，
        # 即使不能下单也能对时，避免「时钟快了 → 把还在交易的 K 线当成已收盘」。
        for base, path in ((self.fut, "/fapi/v1/time"), (self.spot, "/api/v3/time"),
                           ("https://data-api.binance.vision", "/api/v3/time")):
            try:
                t0 = time.time()
                req = urllib.request.Request(base + path)
                req.add_header("User-Agent", "btc-trader/1.0")
                with self.opener.open(req, timeout=10) as r:
                    srv = json.loads(r.read().decode()).get("serverTime")
                t1 = time.time()
                if srv:
                    # 用往返中点估计，抵消网络延迟的一半
                    self._offset = int(srv) - int((t0 + t1) / 2.0 * 1000)
                    return self._offset
            except Exception:
                continue
        # 第48轮修：对时失败不再返回 0 伪装成「零偏移」——调用方需要区分
        # 「真的零偏移」和「压根没对上时」，后者用本机时钟算 closed_bars 会有前视风险。
        self._offset = None
        M.log("      ⚠ 连不上币安的服务器时间接口，无法校准本机时钟（可能需要代理）")
        return None

    def preflight(self):
        """开跑前探一下交易接口通不通，返回 (是否可用, 说明)。

        只探「时间接口」——它不需要 key、不需要权限，通了说明网络到得了币安，
        不通就一定下不了单，早点说清楚比让用户在查余额那一步看到裸超时好。
        """
        for base, path, name in ((self.fut, "/fapi/v1/time", "合约"),
                                 (self.spot, "/api/v3/time", "现货")):
            try:
                req = urllib.request.Request(base + path)
                req.add_header("User-Agent", "btc-trader/1.0")
                with self.opener.open(req, timeout=8) as r:
                    json.loads(r.read().decode())
                return True, "%s接口可达（%s）" % (name, self.endpoint_label())
            except Exception as e:
                last = e
        return False, ("连不上币安交易接口（%s: %s）。多半是这台机器没挂代理 —— "
                       "在 monitor_config.json 的 binance.proxy 里填本地代理地址后再试。"
                       "注意：每日行情走 data-api.binance.vision，"
                       "它能下载不代表交易接口能通。"
                       % (type(last).__name__, last))

    @staticmethod
    def _hint(msg):
        """网络类错误补一句「大概率是没挂代理」，否则用户只看到裸英文。"""
        low = msg.lower()
        keys = ("timed out", "timeout", "10054", "10060", "10061", "urlerror",
                "connection", "ssl", "网络错误")
        if any(k in low for k in keys):
            return (msg + "  ← 这台机器连不上币安【交易】接口。"
                    "① 需要代理的话，在 monitor_config.json 的 binance.proxy 填 "
                    "http://127.0.0.1:7890（Clash 默认端口）这类本地代理地址；"
                    "② 行情走的是 data-api.binance.vision，**它能通不代表交易接口能通**。")
        return msg

    @staticmethod
    def _retryable(msg):
        """这个错误重试一次有没有意义（只对幂等的 GET 用）。"""
        # IP 被限流/封禁（418 / 429 / -1003 / "banned until"）：重试只会延长封禁时间，
        # 必须立刻停下 —— 与 _send_once 的提示、历史教训「连续请求就 418 封 6 分钟」一致。
        # 以前 429 / -1003 返回 True，GET 会自动重试 3 次（1.2s/2.4s），反而更容易升级成 418。
        if "HTTP 418" in msg or "HTTP 429" in msg or "banned until" in msg:
            return False
        if "HTTP 5" in msg:
            return True
        for k in ("-1001", "-1007", "timed out", "timeout",
                  "URLError", "Connection", "网络错误"):
            if k in msg:
                return True
        return False

    def _send_once(self, method, base, path, params, signed, timeout):
        params = dict(params or {})
        if signed:
            if self._offset is None:
                self.sync_time()
            params["timestamp"] = int(time.time() * 1000) + (self._offset or 0)
            # 10000ms（币安上限 60000）：本机时钟常常差十几秒，5 秒窗口太窄，
            # 网络抖动一下就会 -1021。放大到 10 秒，配合 sync_time 的偏移修正更稳。
            params["recvWindow"] = 10000
            qs = urllib.parse.urlencode(params)
            sig = hmac.new(self.secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
            qs = qs + "&signature=" + sig
        else:
            qs = urllib.parse.urlencode(params)
        url = base + path + ("?" + qs if qs else "")
        req = urllib.request.Request(url, method=method)
        req.add_header("X-MBX-APIKEY", self.key)
        req.add_header("User-Agent", "btc-trader/1.0")
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            hint = ""
            # 418 / -1003 = IP 被限流封禁。这时**每次重试都会把解封时间往后推**，
            # 所以必须立刻停手，并把「几点解封」直接告诉用户，而不是丢一串英文。
            if e.code == 418 or "-1003" in body:
                until = ""
                _k = body.find("banned until ")
                if _k >= 0:
                    _num = ""
                    for _ch in body[_k + len("banned until "):]:
                        if _ch.isdigit():
                            _num += _ch
                        else:
                            break
                    if _num:
                        until = time.strftime("%Y-%m-%d %H:%M:%S",
                                              time.localtime(int(_num) / 1000.0))
                hint = ("\n  ⚠ 本机 IP 被币安限流封禁%s。"
                        "【不要反复重试】—— 每重试一次都会把解封时间往后推。"
                        % (("，预计 %s 解封" % until) if until else ""))
            raise RuntimeError("HTTP %d %s -> %s%s" % (e.code, path, body, hint))
        except Exception as e:
            # URLError / socket.timeout / ssl 错误统一成中文，别让用户看裸英文栈
            raise RuntimeError(self._hint(
                "网络错误（%s）：%s: %s" % (path, type(e).__name__, e)))

    def _request(self, method, base, path, params=None, signed=False, timeout=25,
                 retries=None):
        """发一个请求。

        重试策略（很重要，直接关系到会不会下重复单）：
        · **GET（查余额/查持仓/查订单）幂等 → 网络抖动、5xx 自动重试 3 次**
          （429 / 418 / -1003 限流封禁绝不重试：重试只会把解封时间往后推）
        · **POST（下单/划转/设杠杆）绝不自动重试** —— 请求可能已经进撮合了，
          再发一次就是双倍仓位。唯一例外是 -1021（时间戳被拒，请求根本没被受理），
          校准时钟后可以安全重发一次。
        """
        if retries is None:
            retries = 3 if method == "GET" else 1
        attempts = 0
        ts_retried = False
        while True:
            attempts += 1
            try:
                return self._send_once(method, base, path, params, signed, timeout)
            except RuntimeError as e:
                msg = str(e)
                if "-1021" in msg and not ts_retried:
                    # 时间戳被拒 → 请求根本没被受理，重新对时后重发是安全的
                    ts_retried = True
                    self._offset = None
                    self.sync_time()
                    M.log("      ⚠ 币安拒绝时间戳（-1021），已校准时钟偏移 %+d ms，重发一次"
                          % (self._offset or 0))
                    continue
                if attempts < retries and self._retryable(msg):
                    time.sleep(1.2 * attempts)
                    continue
                raise

    # ---------------- 只读 ----------------
    def spot_balances(self):
        acc = self._request("GET", self.spot, "/api/v3/account", signed=True)
        out = {}
        for b in acc.get("balances", []):
            free = to_float(b.get("free"))
            locked = to_float(b.get("locked"))
            if free or locked:
                out[b["asset"]] = {"free": free, "locked": locked,
                                   "total": free + locked}
        return out

    def futures_account(self):
        return self._request("GET", self.fut, "/fapi/v2/account", signed=True)

    # 余额一律走 snapshot()（现货 USDT + 现货 BTC + 合约钱包 + 浮盈 才算完整权益）。
    # 不要再单独暴露「只读现货 USDT」的方法，否则又会有人拿它当权益用。
    def futures_position(self, symbol=None):
        sym = symbol or self.symbol
        # ⚠ 必须是 v2：/fapi/v1/positionRisk 已废弃，测试网会直接返回
        #   {"code":-5000,"msg":"Path ... Method GET is invalid"}（主网可能还兼容，别依赖）。
        data = self._request("GET", self.fut, "/fapi/v2/positionRisk",
                             {"symbol": sym}, signed=True)
        if not isinstance(data, list) or not data:
            raise RuntimeError("positionRisk 返回异常（%r）→ 拒绝把账户当空仓，避免撤错止损"
                               % (data,))
        # ⚠ 严查字段：positionAmt 读不到/NaN 时若按默认 0 处理，真实持仓会被当空仓，
        #   后续 sync_stop_order 因为「不是空头」把全部止损单撤掉 → 仓位裸奔还显示已对齐。
        #   币安对确实无持仓的品种返回字符串 "0"，不会缺字段；缺字段/异常一律报错停止。
        parsed = []
        for p in data:
            if not isinstance(p, dict) or "positionAmt" not in p:
                raise RuntimeError("positionRisk 缺 positionAmt 字段（%r）→ 拒绝继续，防止误判空仓"
                                   % (p,))
            amt, bad = finite_float(p.get("positionAmt"))
            if bad:
                raise RuntimeError("positionRisk 的 positionAmt=%r 异常（NaN/Inf/空）→ 拒绝把持仓当 0"
                                   % p.get("positionAmt"))
            parsed.append((p, amt))
        active = [(p, amt) for p, amt in parsed if abs(amt) > 0]
        # 双向持仓模式（Hedge Mode）下会同时返回多单和空单两条，本脚本按单向逻辑处理，
        # 直接拒绝比「随便取一条」安全得多。
        if len(active) > 1:
            raise RuntimeError(
                "检测到 %s 处于「双向持仓」模式（同时有多单和空单）。"
                "请到币安合约设置里改成「单向持仓」后重跑。" % sym)
        if active:
            p, amt = active[0]
            entry, e_bad = finite_float(p.get("entryPrice"))
            upnl, u_bad = finite_float(p.get("unRealizedProfit"))
            lev, l_bad = finite_float(p.get("leverage"), 1)
            mark, m_bad = finite_float(p.get("markPrice"))
            # 有持仓却读不到成本价/标记价 → 止损会算错，必须报错而不是拿 0 继续
            if e_bad or u_bad or l_bad or m_bad:
                raise RuntimeError("positionRisk 关键字段异常（entry=%r upnl=%r lev=%r mark=%r）"
                                   "→ 拒绝用错误价格算止损" % (p.get("entryPrice"),
                                    p.get("unRealizedProfit"), p.get("leverage"), p.get("markPrice")))
            # isolated 是交易所真实保证金模式：true=逐仓 false=全仓。保留下来，
            # 让 --status 能显示实况、发现「配置写全仓但交易所实际逐仓」的危险错配。
            _iso = p.get("isolated")
            isolated = bool(_iso) if isinstance(_iso, bool) else None
            return {"amt": amt,
                    "entry": entry,
                    "upnl": upnl,
                    "lev": int(lev),
                    "margin": finite_float(p.get("isolatedMargin"))[0],
                    "liq": finite_float(p.get("liquidationPrice"))[0],
                    "mark": mark,
                    "isolated": isolated}
        # 空仓时 positionRisk 同样返回 markPrice（已在响应里，不额外花请求）——
        # 取出来供 build_actions 按「当前标记价」换算开仓数量，而不是用昨日收盘价。
        _m_flat = 0.0
        if parsed and isinstance(parsed[0], tuple) and isinstance(parsed[0][0], dict):
            # ⚠ 用 finite_float：max(nan, 0.0) 仍返回 nan，而 nan 是 truthy，
            #   build_actions 的 `or` 回退不会生效 → qty_problem 对 NaN 恒放行 →
            #   发出 qty_str='NaN' 的无效单。非有限一律回退到参考价。
            _m_flat, _m_bad = finite_float(parsed[0][0].get("markPrice"))
            if _m_bad or _m_flat <= 0:
                _m_flat = 0.0
        return {"amt": 0.0, "entry": 0.0, "upnl": 0.0, "lev": None,
                "margin": 0.0, "liq": 0.0, "mark": _m_flat, "isolated": None}

    def order_status(self, market, order_id):
        base = self.spot if market == "spot" else self.fut
        path = "/api/v3/order" if market == "spot" else "/fapi/v1/order"
        try:
            return self._request("GET", base, path,
                                 {"symbol": self.symbol, "orderId": order_id},
                                 signed=True)
        except Exception:
            return None

    # ---------------- 精度规则 ----------------
    def rules(self, market):
        """从 exchangeInfo 读 LOT_SIZE / MIN_NOTIONAL / PRICE_FILTER，带 24h 缓存。"""
        cache = {}
        if os.path.exists(RULES_CACHE):
            try:
                with open(RULES_CACHE, encoding="utf-8") as f:
                    cache = json.load(f)
            except Exception:
                cache = {}
        # ⚠ 缓存 key 必须带 testnet 标识：实盘和测试网的 stepSize / minNotional 可能不同，
        #   共用一份缓存会让「先跑实盘、再切测试网」时按错的精度下单（-1013 / -1111）。
        # ⚠ 市场键必须归一化：调用方有传 "fut" 也有传 "futures"（build_actions 用
        #   futures，止损路径用 fut），不归一化会写两份缓存 → 24h 缓存命中不了、
        #   多打一次 exchangeInfo（共享 IP 下是 418 的诱因），两份精度还可能不一致。
        mk = "spot" if market == "spot" else "futures"
        ck = "%s:%s:%s" % ("test" if self.testnet else "live", mk, self.symbol)
        hit = cache.get(ck) or {}
        if hit and (time.time() - to_float(hit.get("_at"))) < 86400:
            return hit

        base = self.spot if market == "spot" else self.fut
        path = "/api/v3/exchangeInfo" if market == "spot" else "/fapi/v1/exchangeInfo"
        info = self._request("GET", base, path, {"symbol": self.symbol})
        sym = None
        for s in info.get("symbols", []):
            if s.get("symbol") == self.symbol:
                sym = s
                break
        if not sym:
            raise RuntimeError("exchangeInfo 里找不到 %s" % self.symbol)

        fl = {x.get("filterType"): x for x in sym.get("filters", [])}
        lot = fl.get("LOT_SIZE", {})
        mn = fl.get("MIN_NOTIONAL") or fl.get("NOTIONAL") or {}
        pf = fl.get("PRICE_FILTER", {})
        out = {
            "_at": time.time(),
            "step": to_float(lot.get("stepSize"), 0.00001),
            "min_qty": to_float(lot.get("minQty"), 0.00001),
            "min_notional": to_float(mn.get("notional") or mn.get("minNotional"), 5.0),
            "tick": to_float(pf.get("tickSize"), 0.01),
        }
        cache[ck] = out
        try:
            with open(RULES_CACHE, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return out

    # ---------------- 写操作 ----------------
    def set_leverage(self, lev):
        return self._request("POST", self.fut, "/fapi/v1/leverage",
                             {"symbol": self.symbol, "leverage": int(lev)},
                             signed=True)

    def set_margin_type(self, mt):
        try:
            return self._request("POST", self.fut, "/fapi/v1/marginType",
                                 {"symbol": self.symbol, "marginType": mt},
                                 signed=True)
        except RuntimeError as e:
            if "-4046" in str(e):        # 已经是这个模式，无需修改
                return {"msg": "already " + mt}
            raise

    def spot_market_order(self, side, qty_str):
        return self._request("POST", self.spot, "/api/v3/order",
                             {"symbol": self.symbol, "side": side,
                              "type": "MARKET", "quantity": qty_str},
                             signed=True)

    # 现货账户 ⇄ U 本位合约账户 划转（两个账户的 USDT 是分开的，不划转开不出保证金）
    def transfer(self, direction, amount):
        """
        direction: "in"  = 现货 → 合约（开空前用）
                   "out" = 合约 → 现货（买现货前用）
        """
        # /sapi/v1/asset/transfer 只在实盘提供，测试网（testnet.binance.vision）没有这个端点。
        # 不提前拦住的话会得到一个 404，看起来像「代码有 bug」。
        if self.testnet:
            raise RuntimeError(
                "测试网不提供「现货 ⇄ 合约」划转接口（/sapi/v1/asset/transfer）。"
                "请在测试网手动划转后再跑，或改用实盘小额账户验证。")
        t = "MAIN_UMFUTURE" if direction == "in" else "UMFUTURE_MAIN"
        # ⚠ 必须向下取整，不能四舍五入：可用余额算出来常常带浮点尾巴
        #   （976.9539999999），%.8f 会进位成 976.95400001 → 超过可用余额 → 被拒单。
        amt = math.floor(float(amount) * 1e8) / 1e8
        amt_s = ("%.8f" % amt).rstrip("0").rstrip(".")
        return self._request("POST", self.spot, "/sapi/v1/asset/transfer",
                             {"type": t, "asset": "USDT", "amount": amt_s},
                             signed=True)

    def futures_market_order(self, side, qty_str, reduce_only=False):
        # newOrderRespType=RESULT 必须显式指定：默认是 ACK，返回里的 executedQty /
        # avgPrice 全是 0，日志会写成「成交 0.000 @ 0.00」，看着像没成交。
        p = {"symbol": self.symbol, "side": side, "type": "MARKET",
             "quantity": qty_str, "newOrderRespType": "RESULT"}
        if reduce_only:
            p["reduceOnly"] = "true"
        return self._request("POST", self.fut, "/fapi/v1/order", p, signed=True)

    # ---------------- 止损条件单 ----------------
    # ⚠ 2025-12-09 起币安把条件单（STOP_MARKET / TAKE_PROFIT_MARKET / TRAILING…）
    #   强制迁到 Algo Order 接口。继续往 /fapi/v1/order 发会直接返回：
    #     -4120 Order type not supported for this endpoint.
    #           Please use the Algo Order API endpoints instead.
    #   后果是「开仓成功、止损单挂不上」—— 仓位裸奔，这是最危险的一种失败。
    #   新老字段对照：stopPrice→triggerPrice、newClientOrderId→clientAlgoId、
    #   返回的 orderId→algoId，查询走 openAlgoOrders、撤单走 DELETE algoOrder。
    @staticmethod
    def _norm_algo(o):
        """把算法单的字段归一化成和普通单一样的形状，上层逻辑不用改。"""
        return {
            "orderId": o.get("algoId") or o.get("orderId"),
            "algoId": o.get("algoId"),
            "side": o.get("side"),
            "type": o.get("orderType") or o.get("type"),
            "stopPrice": o.get("triggerPrice") or o.get("stopPrice"),
            "closePosition": o.get("closePosition"),
            "workingType": o.get("workingType"),
            "algoStatus": o.get("algoStatus"),
            "_algo": True,
        }

    def fut_open_orders(self):
        """当前挂着的合约委托（普通单 + 算法条件单，合并成一个列表）。"""
        out = []
        data = self._request("GET", self.fut, "/fapi/v1/openOrders",
                             {"symbol": self.symbol}, signed=True)
        if isinstance(data, list):
            out.extend(data)
        try:
            algo = self._request("GET", self.fut, "/fapi/v1/openAlgoOrders",
                                 {"symbol": self.symbol}, signed=True)
            if isinstance(algo, list):
                out.extend([self._norm_algo(o) for o in algo])
        except Exception as e:
            # 算法单查询失败不能让「止损单已在」的判断变成「一张都没有」→
            # 那样会重复挂单。所以这里把异常往上抛，由调用方报错。
            if _is_missing_endpoint(str(e)):
                pass          # 老环境没有这个接口，忽略
            else:
                raise
        return out

    def fut_stop_market(self, side, stop_px_str, working_type="MARK_PRICE"):
        """
        挂「触发即全平」的止损市价单（Algo Order 接口）。

        用 closePosition=true：触发时把当前持仓一次平光，不用算数量，
        也不会因为 stepSize 取整留下零头。
        """
        p = {"algoType": "CONDITIONAL", "symbol": self.symbol, "side": side,
             "type": "STOP_MARKET", "triggerPrice": stop_px_str,
             "closePosition": "true", "workingType": working_type}
        try:
            return self._request("POST", self.fut, "/fapi/v1/algoOrder", p,
                                 signed=True)
        except Exception as e:
            _m = str(e)
            # 极老的环境还没上线 algoOrder（-404 / 参数不认识），退回旧接口。
            # 反之旧接口在新环境会 -4120，此时不要回退（回退也没用）。
            if _is_missing_endpoint(_m):
                q = {"symbol": self.symbol, "side": side, "type": "STOP_MARKET",
                     "stopPrice": stop_px_str, "closePosition": "true",
                     "workingType": working_type, "timeInForce": "GTC"}
                return self._request("POST", self.fut, "/fapi/v1/order", q,
                                     signed=True)
            raise

    def fut_cancel(self, order_id):
        return self._request("DELETE", self.fut, "/fapi/v1/order",
                             {"symbol": self.symbol, "orderId": order_id},
                             signed=True)

    def fut_cancel_algo(self, algo_id):
        return self._request("DELETE", self.fut, "/fapi/v1/algoOrder",
                             {"symbol": self.symbol, "algoId": algo_id},
                             signed=True)


# ==============================================================================
# 2. 账户快照 & 目标仓位
# ==============================================================================
def snapshot(bnc, price):
    """读账户，算出权益、可用资金、现有仓位。"""
    # 双腿都走合约（long_leg="fut"）时，现货账户根本不参与策略：
    #   · 不会买现货，也就不需要现货 USDT 去划转
    #   · 测试网还会直接 401（现货和合约是两套系统）
    # 所以干脆不查 —— 省一次请求，也少一条无意义的告警。
    if E.LONG_ON_FUT:
        bal = {}
    elif getattr(bnc, "testnet", False) and _SPOT_FAILED["v"]:
        bal = {}
    else:
        try:
            bal = bnc.spot_balances()
        except Exception as e:
            # 币安测试网的现货（testnet.binance.vision）和合约（testnet.binancefuture.com）
            # 是**两套完全独立的系统**：只申请合约 key 时现货接口会 401，域名本身也常常连不上。
            # 双腿都走合约时现货账户本来就该是空的，所以测试网降级成「现货为空」；
            # 实盘则必须抛出 —— 否则会漏算现货里的 USDT，让目标仓位偏小。
            if not getattr(bnc, "testnet", False):
                raise
            bal = {}
            _SPOT_FAILED["v"] = True
            M.log("      ⚠ 测试网读现货账户失败（%s）→ 按现货为空处理（本次运行不再重试）" % e)
            M.log("        （测试网的现货与合约是两套独立系统，只有合约 key 时查不到现货，属正常）")
    btc = bal.get(bnc.base, {"free": 0.0, "locked": 0.0, "total": 0.0})
    usdt = bal.get("USDT", {"free": 0.0, "locked": 0.0, "total": 0.0})
    fut = bnc.futures_position()
    acc = bnc.futures_account()

    spot_qty = btc["total"]
    spot_val = spot_qty * price

    # 合约账户的钱必须计入权益：现货和合约的 USDT 是两个独立账户，
    # 空头平仓后保证金会留在合约账户里，漏掉就会把权益算成 0 → 目标仓位归零。
    fut_wallet, w_bad = finite_float(acc.get("totalWalletBalance"))
    available, a_bad = finite_float(acc.get("availableBalance"))
    # ⚠ NaN 权益会穿透后面所有 equity<=0 的闸门（NaN 比较恒为 False），
    #   算出 NaN 数量、发出无效单；这里直接拒绝，宁可停下也不错算仓位。
    if w_bad or a_bad:
        raise RuntimeError("合约账户余额异常（wallet=%r available=%r，NaN/Inf/缺失）→ 拒绝算仓位"
                           % (acc.get("totalWalletBalance"), acc.get("availableBalance")))

    equity = usdt["total"] + spot_val + fut_wallet + fut["upnl"]
    if equity != equity or equity in (float("inf"), float("-inf")):
        raise RuntimeError("算出的账户权益异常（%r）→ 拒绝下单" % equity)

    return {
        "spot_qty": spot_qty, "spot_free": btc["free"], "spot_val": spot_val,
        "usdt_free": usdt["free"], "usdt_total": usdt["total"],
        "fut_amt": fut["amt"], "fut_entry": fut["entry"], "fut_upnl": fut["upnl"],
        "fut_lev": fut["lev"], "fut_margin": fut["margin"], "fut_liq": fut["liq"],
        "fut_mark": fut.get("mark", 0.0),
        "fut_isolated": fut.get("isolated"),   # 交易所真实保证金模式（None=未读到）
        "fut_wallet": fut_wallet,
        "equity": equity,
        "available": available,
        "wallet": fut_wallet,
        "price": price,
    }


def config_problems(cfg):
    """
    下单前的配置合法性检查 —— 返回问题列表（空 = 可以下单）。

    为什么必须拦：这些参数写错不会崩，而是「静默跑出完全错误的仓」——
    primary_set 写反会全仓反向下单；leverage>3 多头爆仓线抬到 -25% 会被打到；
    short_stop 写 0/负数会让空头裸奔。用户的核心原则是「宁可不下单，也不要下错单」，
    所以这里只报问题、由调用方拒绝下单，绝不「自动改个值继续跑」（那样用户不知道被改了）。
    """
    bad = []
    b = cfg.get("binance") or {}
    s = cfg.get("strategy") or {}

    # NaN/Inf 会绕过所有「<= 0 / > 上限」比较（NaN 与任何数比较恒为 False）→
    # 必须显式查有限性，否则 short_stop=NaN 会让空头止损被静默关闭。
    for key, val in (("leverage", b.get("leverage")),
                     ("exposure_cap", s.get("exposure_cap")),
                     ("short_stop", s.get("short_stop")),
                     ("margin_use_ratio", b.get("margin_use_ratio", 0.995)),
                     ("vt", s.get("vt")),
                     ("atr_n", s.get("atr_n"))):
        try:
            fv = float(val)
        except Exception:
            continue
        if not math.isfinite(fv):
            bad.append("%s=%r 不是有限数字（NaN/Inf 会让所有大小比较失效）" % (key, val))

    # 布尔开关：合法值 = 真 bool / 大小写不敏感的 true,false,yes,no,1,0,on,off 字符串 / 数字 1,0。
    # 重点拦 "maybe" 之类——strict_bool 会按「关闭」兜底，但用户本意可能是开，必须提示。
    # 注意 "false"/"true" 带引号也能被 strict_bool 正确解析，属合法，不该拦。
    _bool_strs = ("true", "false", "yes", "no", "1", "0", "on", "off", "")
    for key in ("enabled", "auto_live", "auto_stop_order"):
        v = b.get(key)
        if isinstance(v, bool):
            continue
        if isinstance(v, str) and v.strip().lower() in _bool_strs:
            continue
        if isinstance(v, (int, float)) and v in (0, 1):
            continue
        bad.append("binance.%s=%r 不是合法布尔（必须是 true/false，或可解析的字符串/1、0）；"
                   "含糊值会被按「关闭」处理，请明确写 true/false → 拒绝下单" % (key, v))
    # 均线参数：必须两个正整数且 fast < slow，否则多空信号整体反转 / ema 除零
    ps = s.get("primary_set")
    try:
        ps = [int(x) for x in ps]
    except Exception:
        ps = []
    if len(ps) != 2 or ps[0] <= 0 or ps[1] <= 0:
        bad.append("strategy.primary_set 必须是两个正整数（当前 %s）" % (s.get("primary_set"),))
    elif ps[0] >= ps[1]:
        bad.append("strategy.primary_set 快线必须小于慢线（当前 %s）——写反会让多空信号整体反转"
                   % (ps,))

    # warmup：引擎用它作信号/ATR 的起始索引。0 会让 i=0 时 sig[-1]/bars[-1]
    #   取到最后一根【未来】K 线，静默前视（_check_args 只挡 <0，漏了 0）。
    try:
        wu = int(s.get("warmup", 60))
    except Exception:
        wu = -1
    if wu <= 0:
        bad.append("strategy.warmup=%s 必须 >= 1：0 会让回测用最后一根未来K线开仓（前视偏差）"
                   % (s.get("warmup"),))

    # 杠杆：1~3×（>3 多头爆仓线 -25%，历史验证会被打到）
    try:
        lev = float(b.get("leverage"))
    except Exception:
        lev = 0.0
    if math.isnan(lev) or math.isinf(lev):
        bad.append("binance.leverage=%s 非法：必须是整数 1/2/3" % b.get("leverage"))
    elif lev <= 0:
        bad.append("binance.leverage 必须 > 0（当前 %s）" % b.get("leverage"))
    elif lev > 3:
        bad.append("binance.leverage=%.1f 超过 3×：多头爆仓线只差 %.0f%%，历史验证会被打到"
                   % (lev, 100.0 / lev))
    elif abs(lev - round(lev)) > 1e-9:
        # 币安 /fapi/v1/leverage 只接受整数杠杆；代码里的 int(lev) 会把 2.5 静默截成 2，
        # 造成「配置/回测/邮件写 2.5、交易所实跑 2×、名义被 short_size_factor 压到 1.98×」
        # 的三方分叉。写小数一律直接拦下，绝不静默截断。
        bad.append("binance.leverage=%s 不是整数（币安只接受整数杠杆，会被 int() 截断成 %d×"
                   "导致实盘与回测分叉）；请填整数 1/2/3" % (b.get("leverage"), int(lev)))

    # 敞口上限：必须 > 0；允许 exposure_cap > leverage（cap 仅作计算上限，回测保证金闸门
    # 与实盘 short_size_factor 都会把有效敞口截到杠杆上限，两边同口径、不再静默分叉。
    # 第50轮已改 lev=3 / cap=3.0，实盘 sf=0.99 → 名义 2.97×，与回测 3.0× 差 1%）。
    try:
        cap = float(s.get("exposure_cap"))
    except Exception:
        cap = 0.0
    if cap <= 0:
        bad.append("strategy.exposure_cap 必须 > 0（当前 %s）" % s.get("exposure_cap"))

    # 空头止损：0/负数 = 裸奔，必须显式确认才允许
    try:
        ss = float(s.get("short_stop", 0))
    except Exception:
        ss = -1.0
    if ss <= 0:
        bad.append("strategy.short_stop=%s：空头没有止损保护（仓位会裸奔）；"
                   "确要关闭请先把策略改为多头专用并确认风险" % s.get("short_stop"))
    elif ss >= 1:
        bad.append("strategy.short_stop=%s 非法：须为 0~1 之间的价格逆行比例"
                   "（≥1 意味着止损价 ≥ 成本价×2，永远不会触发）" % s.get("short_stop"))
    # 多头价格逆行止损：0/空 = 关闭，其余必须 0 < x < 1
    try:
        lstop = float(s.get("long_stop", 0) or 0)
    except (TypeError, ValueError):
        lstop = -1.0
    if not (0 <= lstop < 1):
        bad.append("strategy.long_stop=%s 非法：须为 0（关闭）或 0~1 之间的价格逆行比例"
                   % s.get("long_stop"))

    # 周期对称相位（第53轮，取代旧 17–30 禁多 / 熊底禁空）：顶=减半+half月、底=减半-half月
    try:
        _chm = int(s.get("cycle_half_months", 17))
    except (TypeError, ValueError):
        _chm = -1
    if not (1 <= _chm <= 60):
        bad.append("strategy.cycle_half_months=%s 非法：须为 1~60 的月数（现行 17）"
                   % s.get("cycle_half_months"))

    # 波动率目标：0/负数 → 敞口恒为 0，策略静默永不开仓
    try:
        vt = float(s.get("vt"))
    except Exception:
        vt = 0.0
    if not (vt > 0):
        bad.append("strategy.vt 必须 > 0（当前 %s）：0 会让敞口恒为 0，策略静默不开仓"
                   % s.get("vt"))

    # ATR 窗口：必须 >= 1 的整数
    try:
        an = int(s.get("atr_n", 0))
    except Exception:
        an = 0
    if an < 1:
        bad.append("strategy.atr_n 必须是 >= 1 的整数（当前 %s）" % s.get("atr_n"))

    # 保证金占用比例：1.0 会被 clamp 到 0.999，这里直接提示配置错误
    try:
        mr = float(b.get("margin_use_ratio", 0.995))
    except Exception:
        mr = 1.0
    if mr >= 1.0:
        bad.append("binance.margin_use_ratio=%s 必须 < 1（满仓会被拒单）" % b.get("margin_use_ratio"))

    # 止损触发基准：拼错的小写/别名会被当成 CONTRACT_PRICE 发给交易所导致挂单失败，
    # 且与「击穿判断」口径不一致。只认这两个大写值（缺省按 MARK_PRICE）。
    _wt = str(b.get("stop_working_type") or "MARK_PRICE").upper()
    if _wt not in ("MARK_PRICE", "CONTRACT_PRICE"):
        bad.append("binance.stop_working_type=%r 非法：只能是 MARK_PRICE 或 CONTRACT_PRICE"
                   % b.get("stop_working_type"))
    return bad


def target_of(cfg, bars, sig):
    """目标方向 + 目标敞口（与回测/邮件完全同一口径）。"""
    n = len(bars)
    expo, dvol = M.exposure_at(bars, cfg, n)      # 用最新已收盘那根的波动率
    return int(sig[-1]), float(expo), float(dvol)


def long_stop_lock_guard(tst, target_dir):
    """多头止损触发后的锁仓状态机（条件单由交易所实时触发，本函数只管等信号翻转）。

    状态落 trade_state.json 防快照回滚/重启丢失；返回 (eff_dir, changed, locked, locked_sig, note)。
    """
    td = int(target_dir)
    locked = bool(tst.get("long_stop_locked"))
    lsig = int(to_float(tst.get("long_stop_locked_sig"), 0))
    note = ""
    if locked:
        if td != lsig:
            locked, lsig = False, 0
            note = "多头止损锁仓已解锁（信号翻转），恢复正常开仓"
        else:
            td = 0
            note = "多头止损锁仓中：保持空仓，等下次信号翻转再开仓"
    return td, (td != int(target_dir)), locked, lsig, note


# ==============================================================================
# 3. 生成动作计划（不执行）
# ==============================================================================
def build_actions(cfg, bnc, snap, target_dir, expo, sig_text_now, resize=None,
                  manual_flat_dir=None):
    """
    对比「目标」和「实际」，返回结构化动作列表。
    每条：{kind, market, side, qty(float), qty_str, notional, text}

    关键点：现货账户和 U 本位合约账户的 USDT 是两个独立账户，必须显式划转。
    所以这里用「预演余额」（proj_spot_usdt / proj_fut_avail）逐条推演，
    平仓所得、卖出所得都算进去，避免「明明有钱却说余额不足」。

    resize：持仓期间要不要按当日波动率调仓。
        None → 读 config 的 binance.resize_on_drift（默认 false）
        false（默认）= 只在进场那天定名义，持有期间**不动**（= 回测口径）
        true  = 每天把名义对齐到「当日权益 × 当日敞口」（旧行为）
        ⚠ 实测每日再平衡 9 年终值 55.97×，而回测（持仓不动）是 162.62×，差 −65.6%，
          10 年里 9 年负贡献。所以默认必须是 false，否则实盘跑出来的不是回测的那个策略。
    """
    b = cfg["binance"]
    # ⚠ 下单是市价单，数量必须与回测「units = 名义 / 实际成交价」同口径。
    # 以前直接用调用方传的 price（= 昨日收盘价 bars[-1].close），隔夜跳空 3~5% 时，
    # 目标名义按权益×敞口算对了，BTC 数量却按昨日价换算 → 实际开出名义整体偏大/偏小。
    # 优先用 positionRisk 里现成的当前标记价（零额外请求），读不到再回退参考价。
    # ⚠ 同 futures_position 空仓分支：两处都必须挡 NaN/Inf，否则 NaN 穿透
    #   qty_problem（`q*NaN < need` 恒 False）会发出 qty_str='NaN' 的无效单。
    price, _p_bad = finite_float(snap.get("fut_mark"))
    if _p_bad or price <= 0:
        price, _p_bad = finite_float(snap.get("price"))
        if _p_bad:
            price = 0.0
    tol = float(b.get("rebalance_tolerance", 0.02))
    min_notional_cfg = float(b.get("min_notional_usdt", 20.0))
    fee_buffer = float(b.get("fee_buffer", 0.002))
    lev = max(1, int(to_float(b.get("leverage"), 1)))   # 0 或空会除零，兜到 1
    if resize is None:
        # 同 auto_stop_order：to_float("true")==0 → 带引号的 "true" 会被当 false
        resize = M.strict_bool(b.get("resize_on_drift"), "binance.resize_on_drift",
                               default=False)

    acts, notes = [], []
    equity = snap["equity"]
    if equity <= 0:
        notes.append("账户权益为 0（USDT/现货/合约都没有余额），无法计算目标仓位。")
        return acts, notes

    # 交易所精度
    try:
        r_spot = bnc.rules("spot")
        r_fut = bnc.rules("futures")
    except Exception as e:
        notes.append("读取交易所精度规则失败：%s → 不下单（避免精度错误拒单）" % e)
        # ⚠ 必须产出 blocked 动作：只返回空 acts 会被 _execute 当成「✔ 已对齐」，
        #   首轮直接 return True 并写 last_live_bar —— 该平/该调的仓被跳过却报成功、不告警。
        acts.append({"kind": "blocked", "market": "futures", "side": "-",
                     "qty": 0.0, "qty_str": "0", "notional": 0.0,
                     "text": "读取交易所精度规则失败：%s → 不下单（请检查网络后重跑）" % e})
        return acts, notes

    notes.append("交易所最小下单：现货 %s %s / %.0f USDT，合约 %s %s / %.0f USDT"
                 % (_num(r_spot["min_qty"]), bnc.base, r_spot["min_notional"],
                    _num(r_fut["min_qty"]), bnc.symbol, r_fut["min_notional"]))

    target_notional = equity * expo
    sf = M.short_size_factor(lev, expo)
    # 多头走合约（E.LONG_ON_FUT）时两条腿都在合约账户；
    # 只有「多头现货」模式才买现货。敞口 >1 时必须走合约 —— 现货买不到超过权益的量。
    want_fut_dir = target_dir if (target_dir < 0 or E.LONG_ON_FUT) else 0
    want_spot_dir = target_dir if (target_dir > 0 and not E.LONG_ON_FUT) else 0
    target_spot_qty = (target_notional / price) if want_spot_dir > 0 else 0.0
    target_fut_qty = (target_notional * sf / price) if want_fut_dir != 0 else 0.0

    # 浮点残值归零（必须放在所有「有没有持仓」判断之前）：
    # 平仓后交易所可能留 -1e-17 这种尾巴，它会让「有持仓」成立，
    # 然后 qty_problem 按 stepSize 取整成 0 → 每轮跳过 → 仓位彻底卡死。
    have_fut = snap["fut_amt"]
    if abs(have_fut) <= float(r_fut["step"]) * 0.5:
        have_fut = 0.0
    # 现货残值同理归零：清仓时向下取整必留 dust，不归零会让「同向已有现货」分支
    # 把目标设成 dust（diff=0 报已对齐），之后做多信号永远不买入。
    have_spot = snap["spot_qty"]
    if abs(have_spot) <= float(r_spot["step"]) * 0.5:
        have_spot = 0.0

    # ---- 用户手动平仓后的静默期（manual_flat_dir）：本段信号保持空仓、不自动买回 ----
    # 信号一旦变成 0 或反方向（下一轮翻转），由 _execute 清除 manual_flat_dir 自动恢复。
    if manual_flat_dir and int(manual_flat_dir) != 0 and target_dir == int(manual_flat_dir):
        notes.append("⏸ 你手动平掉了该方向仓位：信号翻转前脚本保持空仓、不自动买回"
                     "（下次信号变化自动恢复；要立即按当前信号进场，手动跑 --live --force）。")
        return acts, notes

    # ---- 持仓期间不调仓（回测口径）----
    # 回测引擎只在「进场那根」按 权益×敞口 定名义，之后整段持有不再动。
    # 如果这里每天按当日敞口重算目标，就等于给策略偷偷加了一个「每日再平衡」，
    # 实测会把 162.62× 打成 55.97×。所以只要同方向已经有仓位，就把目标设成「现有仓位」，
    # 让下面的差额逻辑自然判定「已对齐」—— 只保留方向翻转/清仓的判断。
    if not resize and target_dir != 0:
        if want_spot_dir > 0 and have_spot > 0:
            target_spot_qty = have_spot
            target_notional = target_spot_qty * price
        elif want_fut_dir != 0 and have_fut != 0 and \
                (have_fut > 0) == (want_fut_dir > 0):
            # 同方向已有合约仓位 → 沿用进场时的名义（多头合约、空头都走这里）
            target_fut_qty = abs(have_fut)
            target_notional = target_fut_qty * price

    if resize:
        notes.append("账户权益 %.2f USDT × 敞口 %.2f× = 目标名义 %.2f USDT"
                     % (equity, expo, target_notional))
    elif target_dir != 0 and (
            (want_spot_dir > 0 and snap["spot_qty"] > 0) or
            (want_fut_dir != 0 and have_fut != 0 and
             (have_fut > 0) == (want_fut_dir > 0))):
        notes.append("持仓期间不调仓：沿用进场时的名义 %.2f USDT"
                     "（今天若重新进场会用 权益 %.2f × 敞口 %.2f× = %.2f USDT）"
                     % (target_notional, equity, expo, equity * expo))
    else:
        notes.append("账户权益 %.2f USDT × 敞口 %.2f× = 目标名义 %.2f USDT（今天进场，按此定仓）"
                     % (equity, expo, target_notional))
    if want_fut_dir != 0 and lev > 0:
        notes.append("目标占用保证金 ≈ %.2f USDT（名义 ÷ %g×，占权益 %.0f%%）"
                     % (target_notional / lev, lev,
                        (target_notional / lev / equity * 100) if equity else 0.0))

    # 预演余额：平仓/卖出所得都会改变可用资金
    proj_spot_usdt = snap["usdt_free"]
    proj_fut_avail = snap["available"]
    min_move = 1.0          # 划转低于 1 USDT 没意义（与下面提示文案一致）

    # ---------- 1) 先平反向腿 ----------
    # （have_fut 已在上面算好，并已把浮点残值归零）

    # 平掉的条件：① 目标空仓；② 现有合约腿与目标方向相反；
    #             ③ 「多头现货」模式下目标做多（合约腿一律平掉，改回现货）。
    _need_close = (have_fut != 0 and
                   (want_fut_dir == 0 or (have_fut > 0) != (want_fut_dir > 0)))
    if _need_close:
        q = abs(have_fut)
        # 平空 = 买入，平多 = 卖出。以前这里恒写 BUY，遇到「合约多头」时
        # reduceOnly 买单会被币安直接拒掉（-2022 ReduceOnly Order is rejected）。
        side = "BUY" if have_fut < 0 else "SELL"
        # reduceOnly 单豁免 minNotional（币安 -4164 "unless you choose reduce only"），
        # 否则小仓位（名义 < 100U）会永远平不掉。
        bad, why = qty_problem(q, price, r_fut, min_notional_cfg, reduce_only=True)
        if bad:
            notes.append("合约持仓 %+.3f 想平掉，但%s → 跳过（请在币安手动平仓）。" % (have_fut, why))
            # 平不掉就绝不能继续往下开反向仓 —— 否则会变成「多空双开」。
            # ⚠ 必须产出一个「失败」动作：如果只 return 空 acts，_execute 会判定
            #   「✔ 已对齐」并返回成功 —— 明明仓位没平掉，却报一切正常。
            acts.append({"kind": "blocked", "market": "futures", "side": "-",
                         "qty": 0.0, "qty_str": "0", "notional": 0.0,
                         "text": "合约持仓 %+.6f 无法平仓：%s（请到币安手动平仓）"
                                 % (have_fut, why)})
            return acts, notes
        else:
            acts.append({"kind": "fut_close", "market": "futures", "side": side,
                         "qty": q, "qty_str": fmt_qty(q, r_fut["step"]),
                         "notional": q * price,
                         "text": "平合约%s头 %s（reduceOnly 市价%s）"
                                 % ("空" if have_fut < 0 else "多", _num(q),
                                    "买入" if side == "BUY" else "卖出")})
        # 平仓释放的保证金：逐仓的 isolatedMargin 已经含未实现盈亏，
        # 再单独加一次 upnl 会重复计算（曾导致多划转一笔）。
        released = (snap["fut_margin"] if snap["fut_margin"] > 0
                    else q * price / max(lev, 1) + snap["fut_upnl"])
        proj_fut_avail += max(released, 0.0)
        have_fut = 0
        if want_fut_dir != 0:
            # 还要反向开仓 → 本轮只平，下一轮再开。
            # 刚平完就 set_margin_type / 开新仓，可能撞上交易所仓位状态还没刷新（-4168），
            # 结果是「平了但没开成」，虽然下一轮能补，但会多一次裸露风险。
            notes.append("已平仓，下一轮对账再开%s头（最多 3 轮）。"
                         % ("多" if want_fut_dir > 0 else "空"))
            return acts, notes

    # 现货残值同理：小于半个 step 的零头不当作持仓（否则每轮都提示「零头只能手动处理」）
    if snap["spot_qty"] >= float(r_spot["step"]) * 0.5 and want_spot_dir == 0:
        # 卖「可用」而不是「总量」：有挂单/冻结时卖总量会被拒（余额不足）
        q = snap["spot_free"]
        if snap["spot_qty"] - q > 1e-9:
            notes.append("现货有 %.8f %s 被挂单或冻结，本次只卖可用的 %.8f。"
                         % (snap["spot_qty"] - q, bnc.base, q))
        bad, why = qty_problem(q, price, r_spot, min_notional_cfg)
        if bad:
            if q > 0 or snap["spot_qty"] > 0:
                notes.append("现货 %.8f %s 想清掉，但%s → 跳过（零头只能手动处理）。"
                             % (snap["spot_qty"], bnc.base, why))
                # 零头（价值 < min_notional）无所谓，只提示；
                # 但如果金额并不小却清不掉（多半被挂单冻结），必须报失败 ——
                # 否则会静默「✔ 已对齐」，而现货其实还压在那里。
                if snap["spot_val"] >= min_notional_cfg:
                    acts.append({"kind": "blocked", "market": "spot", "side": "-",
                                 "qty": 0.0, "qty_str": "0", "notional": 0.0,
                                 "text": "现货 %.6f %s（%.2f USDT）无法清掉：%s"
                                         "（请到币安手动处理）"
                                         % (snap["spot_qty"], bnc.base,
                                            snap["spot_val"], why)})
                    return acts, notes
        else:
            acts.append({"kind": "spot_sell_all", "market": "spot", "side": "SELL",
                         "qty": q, "qty_str": fmt_qty(q, r_spot["step"]),
                         "notional": q * price,
                         "text": "卖出现货 %.6f %s（全部清掉，转成 USDT）"
                                 % (q, bnc.base)})
            proj_spot_usdt += q * price * (1.0 - fee_buffer)

    # ---------- 2) 建目标腿 ----------
    if want_spot_dir > 0:
        diff = target_spot_qty - snap["spot_qty"]
        diff_notional = abs(diff) * price
        # 容忍度：差额小于「目标名义 × tol」且小于最小下单额 → 不动
        dead = max(target_notional * tol, min_notional_cfg, r_spot["min_notional"])
        if diff_notional < dead:
            if target_notional < min_notional_cfg:
                notes.append("目标名义只有 %.2f USDT，低于最小下单额 %.0f USDT → 不值得下单。"
                             % (target_notional, min_notional_cfg))
            else:
                notes.append("现货与目标差 %.2f USDT（< 容忍 %.2f），视为已对齐，不动。"
                             % (diff_notional, dead))
        elif diff > 0:
            need_usdt = diff * price / (1.0 - fee_buffer)
            # 现货 USDT 不够 → 从合约账户划转（合约可用要扣掉已有持仓占用的保证金）
            if proj_spot_usdt < need_usdt and proj_fut_avail > 0:
                move = min(need_usdt - proj_spot_usdt, proj_fut_avail)
                move = math.floor(move * 1e8) / 1e8
                if move >= min_move:
                    acts.append({"kind": "transfer_out", "market": "transfer",
                                 "side": "->", "qty": move, "qty_str": "%.2f" % move,
                                 "notional": move,
                                 "text": "划转 %.2f USDT：合约账户 → 现货账户（买现货要用）"
                                         % move})
                    proj_spot_usdt += move
                    proj_fut_avail -= move
                else:
                    notes.append("合约可用仅 %.2f USDT，不足 1 USDT 起划，跳过划转。"
                                 % proj_fut_avail)

            # 买入受现货 USDT 约束（合约浮盈不能直接买现货）
            spend_cap = proj_spot_usdt * (1.0 - fee_buffer)
            buy_qty = min(diff, spend_cap / price)
            bad, why = qty_problem(buy_qty, price, r_spot, min_notional_cfg)
            if bad:
                notes.append("现货 USDT 可用 %.2f，买不了 %.6f %s（%s）→ 跳过买入。"
                             % (proj_spot_usdt, diff, bnc.base, why))
            else:
                buy_qty = float(fmt_qty(buy_qty, r_spot["step"]))
                if buy_qty < diff * 0.999:
                    notes.append("现货 USDT 只够买 %.6f（目标差 %.6f），按可用余额截断。"
                                 % (buy_qty, diff))
                acts.append({"kind": "spot_buy", "market": "spot", "side": "BUY",
                             "qty": buy_qty, "qty_str": fmt_qty(buy_qty, r_spot["step"]),
                             "notional": buy_qty * price,
                             "text": "现货买入 %.6f %s（≈ %.2f USDT）"
                                     % (buy_qty, bnc.base, buy_qty * price)})
        else:
            q = -diff
            # 卖「可用」而不是「总量」：有挂单/冻结时卖总量会被拒（余额不足）。
            # 与上面清仓分支（spot_sell_all 用 spot_free）口径一致。
            _free = to_float(snap.get("spot_free"), 0.0)
            if q > _free:
                notes.append("现货需减仓 %.6f %s，但可用仅 %.6f（其余被挂单冻结）→ 按可用余额截断。"
                             % (q, bnc.base, _free))
                q = _free
            bad, why = qty_problem(q, price, r_spot, min_notional_cfg)
            if bad:
                notes.append("需要减仓 %.6f %s，但%s → 跳过。" % (-diff, bnc.base, why))
            else:
                acts.append({"kind": "spot_reduce", "market": "spot", "side": "SELL",
                             "qty": q, "qty_str": fmt_qty(q, r_spot["step"]),
                             "notional": q * price,
                             "text": "现货减仓 %.6f %s（≈ %.2f USDT）"
                                     % (q, bnc.base, q * price)})

    if want_fut_dir != 0:
        _long = want_fut_dir > 0
        _side_open = "BUY" if _long else "SELL"
        _side_close = "SELL" if _long else "BUY"
        _dtxt = "多" if _long else "空"

        if have_fut != 0 and (have_fut > 0) != _long:
            # 理论上第 1 步已经平掉；留个保险，避免同一轮里既平又开
            notes.append("⚠ 合约持仓 %+.3f 与目标%s头方向相反 → 本轮先平仓，下一轮再开。"
                         % (have_fut, _dtxt))
            return acts, notes

        if have_fut == 0:
            # 开仓需要合约账户里有保证金：不够就从现货划转。
            # 按「实际要开的量」算（target_fut_qty 已含保证金缓冲），
            # 不能按 target_notional 算 —— 否则会把现货余额整锅搬走，还多搬。
            # ⚠ 先按 stepSize 取整再算，否则会把「取整后被砍掉的那一截」也划过去，
            #   白白留在合约账户里（1000 U 账户开 0.002 曾划 248 却只用到 200）。
            _want_round = float(fmt_qty(target_fut_qty, r_fut["step"])) or target_fut_qty
            need_margin = (_want_round * price) / lev / (1.0 - fee_buffer)
            if proj_fut_avail < need_margin and proj_spot_usdt > 0:
                if getattr(bnc, "testnet", False):
                    # 测试网根本没有划转接口，生成动作只会得到一个必然失败的单
                    notes.append("⚠ 测试网不支持「现货 ⇄ 合约」划转：请到合约测试网直接领取虚拟 USDT"
                                 "（当前合约可用 %.2f，需要 %.2f）。"
                                 % (proj_fut_avail, need_margin))
                else:
                    move = min(need_margin - proj_fut_avail, proj_spot_usdt)
                    move = math.floor(move * 1e8) / 1e8
                    if move >= min_move:
                        acts.append({"kind": "transfer_in", "market": "transfer",
                                     "side": "<-", "qty": move, "qty_str": "%.2f" % move,
                                     "notional": move,
                                     "text": "划转 %.2f USDT：现货账户 → 合约账户（开%s要保证金）"
                                             % (move, _dtxt)})
                        proj_fut_avail += move
                        proj_spot_usdt -= move
                    else:
                        notes.append("现货 USDT 仅 %.2f，不足 1 USDT 起划，跳过划转。"
                                     % proj_spot_usdt)

            avail = proj_fut_avail
            # 保证金占用比例（默认 99.5%）：全仓模式下按 100% 开满时，手续费、
            # 维持保证金、可用余额的毫秒级波动都会让交易所判「保证金不足」(-2019)。
            # 留 0.5% 比 fee_buffer 的 0.2% 更稳；可配置，但封顶 0.999（不允许填 1.0）。
            _mratio = to_float(b.get("margin_use_ratio"), 0.995)
            _mratio = min(max(_mratio, 0.5), 0.999)
            max_notional = avail * lev * _mratio
            # 必须取 min：写成 want = max_notional/price 会在「可用略小于目标」时
            # 把仓位开到 0.998×，吃掉保证金缓冲，满仓时直接被拒单。
            want = min(target_fut_qty, max_notional / price)
            if max_notional < target_notional:
                notes.append("合约可用保证金 %.2f USDT 只够开 %.2f USDT 名义（目标 %.2f），按可用截断。"
                             % (avail, max_notional, target_notional))
            bad, why = qty_problem(want, price, r_fut, min_notional_cfg)
            if bad:
                notes.append("可用保证金不足，开不出最小%s头仓位（%s）→ 跳过。" % (_dtxt, why))
                # 目标名义本身够大（不是账户太小），却因可用保证金被截断到开不出来 →
                # 必须产出 blocked 让 _execute 判失败，否则会显示「✔ 已对齐」并写 last_live_bar。
                if target_notional >= max(min_notional_cfg,
                                          to_float(r_fut.get("min_notional"), 0.0)):
                    acts.append({"kind": "blocked", "market": "futures", "side": "-",
                                 "qty": 0.0, "qty_str": "0", "notional": 0.0,
                                 "text": "目标%s头名义 %.2f USDT，但%s（可用保证金不足/低于最小下单）"
                                         "→ 本轮无法开仓" % (_dtxt, target_notional, why)})
            else:
                want = float(fmt_qty(want, r_fut["step"]))
                acts.append({"kind": "fut_setup", "market": "futures", "side": "-",
                             "qty": 0.0, "qty_str": "0", "notional": 0.0,
                             "text": "设置 %s 为 %s %s %g×"
                                     % (bnc.symbol, b["margin_type"], E.MARGIN_CN, lev)})
                acts.append({"kind": "fut_open", "market": "futures", "side": _side_open,
                             "qty": want, "qty_str": fmt_qty(want, r_fut["step"]),
                             "notional": want * price,
                             "text": "开合约%s头 %s %s（市价%s，%s %g×，占用保证金 ≈ %.2f USDT）"
                                     % (_dtxt, _num(want), bnc.symbol,
                                        "买入" if _long else "卖出", E.MARGIN_CN, lev,
                                        want * price / lev)})
                if sf < 1.0:
                    notes.append("已按 %.1f%% 缩量留保证金缓冲（满仓时保证金会占满）。"
                                 % (sf * 100))
        else:
            # 已有同向合约仓位：只在明显偏离时调整
            have = abs(have_fut)
            diff = target_fut_qty - have
            # ⚠ 杠杆对齐必须独立于「仓位是否要调」：resize_on_drift=false 时
            #   target_fut_qty=have、diff=0，会直接走「不动」分支；若只把改杠杆写在
            #   diff>0 分支里，配置从 2× 升到 3× 后交易所杠杆会一直滞留 2×，
            #   保证金占用 ~99% 而非 83.3%，与回测/邮件分叉（#161）。
            _cur_lev = int(snap.get("fut_lev") or 0)
            if _cur_lev and _cur_lev != lev:
                # 只改杠杆，不动保证金模式 —— 有持仓时币安会拒绝改 marginType（-4168）
                acts.append({"kind": "fut_leverage", "market": "futures", "side": "-",
                             "qty": 0.0, "qty_str": "0", "notional": 0.0,
                             "text": "调整 %s 杠杆 %d× → %g×（保证金占用随之变化）"
                                     % (bnc.symbol, _cur_lev, lev)})
                # 改杠杆后现有仓位的保证金 = 现有名义 ÷ 新杠杆
                proj_fut_avail = max(snap["fut_wallet"] - have * price / lev, 0.0)
            if abs(diff) * price < max(target_notional * tol, r_fut["min_notional"],
                                       min_notional_cfg):
                notes.append("合约%s头 %s 已接近目标 %s，不动。"
                             % (_dtxt, _num(have), _num(target_fut_qty)))
            elif diff > 0:
                # 加仓：先确认杠杆对（上面已加 fut_leverage 动作），再确认钱够。
                need_m = (diff * price) / lev / (1.0 - fee_buffer)
                if proj_fut_avail < need_m and proj_spot_usdt > 0:
                    if getattr(bnc, "testnet", False):
                        notes.append("⚠ 测试网不支持「现货 ⇄ 合约」划转：请到合约测试网直接领取虚拟 USDT"
                                     "（当前合约可用 %.2f，需要 %.2f）。"
                                     % (proj_fut_avail, need_m))
                    else:
                        move = min(need_m - proj_fut_avail, proj_spot_usdt)
                        move = math.floor(move * 1e8) / 1e8
                        if move >= min_move:
                            acts.append({"kind": "transfer_in", "market": "transfer",
                                         "side": "<-", "qty": move, "qty_str": "%.2f" % move,
                                         "notional": move,
                                         "text": "划转 %.2f USDT：现货账户 → 合约账户（%s头加仓要保证金）"
                                                 % (move, _dtxt)})
                            proj_fut_avail += move
                            proj_spot_usdt -= move
                        else:
                            notes.append("现货 USDT 仅 %.2f，不足 1 USDT 起划，跳过划转。"
                                     % proj_spot_usdt)
                if proj_fut_avail < need_m:
                    _cap_qty = proj_fut_avail * lev * (1.0 - fee_buffer) / price
                    notes.append("合约可用 %.2f USDT 不足加仓所需保证金 %.2f → 只加到可用上限 %.6f。"
                                 % (proj_fut_avail, need_m, _cap_qty))
                    diff = min(diff, _cap_qty)
                # 先按 step 向下取整再入动作：以前 act["qty"] 存原始小数、qty_str 才取整，
                # -2019 缩量重试按 qty*0.95 再取整可能回到同一个数量 → 必然再被拒。
                diff = float(fmt_qty(diff, r_fut["step"]))
                bad, why = qty_problem(diff, price, r_fut, min_notional_cfg)
                if bad:
                    notes.append("%s头需要加仓 %.6f，但%s → 跳过。" % (_dtxt, diff, why))
                else:
                    acts.append({"kind": "fut_add", "market": "futures", "side": _side_open,
                                 "qty": diff, "qty_str": fmt_qty(diff, r_fut["step"]),
                                 "notional": diff * price,
                                 "text": "%s头加仓 %s %s（≈ %.2f USDT，占用保证金 ≈ %.2f）"
                                         % (_dtxt, _num(diff), bnc.symbol, diff * price,
                                            diff * price / lev)})
            else:
                q = float(fmt_qty(-diff, r_fut["step"]))
                bad, why = qty_problem(q, price, r_fut, min_notional_cfg, reduce_only=True)
                if bad:
                    notes.append("%s头需要减仓 %.6f，但%s → 跳过。" % (_dtxt, q, why))
                else:
                    acts.append({"kind": "fut_reduce", "market": "futures", "side": _side_close,
                                 "qty": q, "qty_str": fmt_qty(q, r_fut["step"]),
                                 "notional": q * price,
                                 "text": "%s头减仓 %s %s（reduceOnly）" % (_dtxt, _num(q), bnc.symbol)})

    # ---------- 3) 目标空仓 ----------
    if target_dir == 0:
        if snap["fut_amt"] == 0 and snap["spot_qty"] <= 0:
            notes.append("已是空仓，无需操作。")
        elif snap["fut_amt"] == 0:
            notes.append("已无合约持仓。")

    return acts, notes


# ==============================================================================
# 4. 执行
# ==============================================================================
def run_action(bnc, act, cfg):
    """执行一条动作，返回 (成功, 订单号, 说明)。"""
    b = cfg["binance"]
    kind = act["kind"]
    # 兜底：数量取整后为 0 的订单一定失败，宁可跳过也不要发出去
    # （fut_setup / fut_leverage / blocked 不带数量，必须豁免，否则会被误杀）
    if kind not in ("fut_setup", "fut_leverage", "blocked") and \
            str(act.get("qty_str")) in ("", "0", "0.0"):
        return False, "-", "数量取整后为 0，已跳过（避免无效订单）"
    try:
        if kind == "blocked":
            # 不是真下单，是「这条腿没法处理」的信号 —— 让 _execute 立即停下并报失败，
            # 而不是静默当成「已对齐」。
            return False, "-", act.get("text") or "该动作被跳过"

        if kind == "fut_setup":
            bnc.set_margin_type(b["margin_type"])
            bnc.set_leverage(b["leverage"])
            return True, "-", "已设置 %s %s %g×" % (b["margin_type"], E.MARGIN_CN,
                                                     float(b["leverage"]))

        if kind == "fut_leverage":
            # 只改杠杆。有持仓时不能改 marginType（币安 -4168），所以单独一条动作。
            bnc.set_leverage(b["leverage"])
            return True, "-", "已把杠杆调到 %g×" % float(b["leverage"])

        if kind in ("fut_close", "fut_reduce", "fut_add", "fut_open"):
            _ro = kind in ("fut_close", "fut_reduce")
            _note = ""
            try:
                r = bnc.futures_market_order(act["side"], act["qty_str"], reduce_only=_ro)
            except Exception as e:
                _msg = str(e)
                # 只认「保证金不足」这一类。别把 -4131（持仓方向/价格带不匹配）
                # 也算进来 —— 那种错误缩量重试一样会失败，只是多打一次请求。
                _short_margin = ("-2019" in _msg
                                 or "Margin is insufficient" in _msg)
                if _ro and ("-2022" in _msg or "ReduceOnly" in _msg):
                    # 快照之后仓位已经没了（被止损单打掉 / 手动平了 / 上一轮已平），
                    # reduceOnly 单会被 -2022 拒掉。这不是失败 —— 目标状态已经达成。
                    # 但也不能无条件当成功：万一是方向搞反了（快照过期），
                    # 仓位其实还在。所以重读一次仓位再下结论。
                    try:
                        _left = to_float(bnc.futures_position().get("amt"))
                    except Exception:
                        _left = None
                    if _left is not None and abs(_left) < 1e-9:
                        return True, "-", "仓位已不存在（可能已被止损单平掉），视为已平仓"
                    return False, "-", (
                        "reduceOnly 平仓被 -2022 拒绝，但当前持仓仍为 %s"
                        "（方向可能与预期不符）→ 请到币安核对"
                        % ("%+.6f" % _left if _left is not None else "未知"))
                if kind in ("fut_open", "fut_add") and _short_margin:
                    # 动态降档：交易所仍判「保证金不足」时，按 95% 缩量重试一次。
                    # 全仓模式下「按可用×杠杆开满」很容易踩到这条（手续费、
                    # 维持保证金、可用余额的毫秒级波动都会让它差一点点）。
                    _rule = bnc.rules("fut")
                    # 以实际发出的 qty_str 为基准缩量：以前用原始 qty（未取整）算，
                    # 0.0129*0.95=0.012255 取整仍是 0.012，与首次发出量相同 → 必然再 -2019。
                    _q1 = to_float(act.get("qty_str")) or to_float(act.get("qty"))
                    _px = (to_float(act.get("notional")) / _q1) if _q1 > 0 else 0.0
                    _q2 = float(fmt_qty(_q1 * 0.95, _rule["step"]))
                    _min_n = max(to_float(b.get("min_notional_usdt"), 20.0),
                                 to_float(_rule.get("min_notional"), 0.0))
                    if _q2 > 0 and _px > 0 and _q2 * _px >= _min_n:
                        M.log("        ⚠ 保证金不足 → 自动缩量 5%% 重试：%s（原 %s）"
                              % (fmt_qty(_q2, _rule["step"]), act["qty_str"]))
                        r = bnc.futures_market_order(act["side"],
                                                     fmt_qty(_q2, _rule["step"]),
                                                     reduce_only=_ro)
                        act["qty"] = _q2
                        act["qty_str"] = fmt_qty(_q2, _rule["step"])
                        act["notional"] = _q2 * _px
                        _note = " · 保证金不足已自动缩量 5%"
                    else:
                        raise
                else:
                    raise
            oid = r.get("orderId", "-")
            # 下单响应（newOrderRespType=RESULT）已经明确 FILLED 且有成交量时，
            # 不必再查一次 orderStatus —— 每次查询都是额外的权重，
            # 测试网共享 IP 配额极低，能省一次是一次。
            _r_status = str(r.get("status") or "").upper()
            # 第48轮修：成交确认必须用 finite_float 挡 NaN/Inf —— max(nan, x) 仍返回 nan，
            # 会让 `filled <= 0` 与 `0 < filled < need` 全为 False，把 0/部分成交当全平，
            # 撤光止损后剩余仓位裸奔。非有限一律按 0 成交停下告警。
            _r_filled, _b1 = finite_float(r.get("executedQty"))
            _r_avg, _b2 = finite_float(r.get("avgPrice"))
            _r_filled = 0.0 if _b1 else _r_filled
            _r_avg = 0.0 if _b2 else _r_avg
            # ⚠ 除了 FILLED + 有成交量，还要求「均价 > 0」才跳过查询。
            #   实测测试网 RESULT 响应里 avgPrice 是 0，日志会写成「成交 0.1096 @ 0.00」，
            #   看着像没成交。均价为 0 时补查一次。
            st = {} if (_r_status == "FILLED" and _r_filled > 0 and _r_avg > 0) \
                else (bnc.order_status("futures", oid) or {})
            status = st.get("status") or r.get("status") or "SENT"
            # ⚠ 不能写 `st.get(x) or r.get(x)`：查询接口返回的 executedQty 是**字符串 "0"**，
            #   而 "0" 是 truthy，`or` 根本不会回退到下单响应里的真实成交量 →
            #   日志永远显示「成交 0」，而且「没成交」还被当成成功，下一轮重复下单。
            #   取两者最大值才是对的。
            _s_filled, _b3 = finite_float(st.get("executedQty"))
            _s_avg, _b4 = finite_float(st.get("avgPrice"))
            filled = max(0.0 if _b3 else _s_filled, _r_filled)
            avg = max(0.0 if _b4 else _s_avg, _r_avg)
            if filled <= 0 and status not in ("NEW", "PARTIALLY_FILLED"):
                # 状态说成交了，但成交量是 0 —— 对不上，宁可停下让人查，也别继续加仓
                return False, oid, ("%s · 成交 0（订单状态与成交量不一致，已停止，"
                                    "请到币安核对 #%s）" % (status, oid))
            if avg > 0:
                return True, oid, "%s · 成交 %s @ %.2f%s" % (status, _num(filled), avg, _note)
            # 均价拿不到时不要写 0.00（会让人以为没成交），如实说明
            return True, oid, "%s · 成交 %s（交易所未返回均价）%s" % (
                status, _num(filled), _note)

        if kind in ("transfer_in", "transfer_out"):
            direction = "in" if kind == "transfer_in" else "out"
            r = bnc.transfer(direction, act["qty"])
            tid = r.get("tranId", "-")
            return True, tid, "划转成功 · %.2f USDT（tranId %s）" % (act["qty"], tid)

        if kind in ("spot_buy", "spot_sell_all", "spot_reduce"):
            r = bnc.spot_market_order(act["side"], act["qty_str"])
            oid = r.get("orderId", "-")
            st = bnc.order_status("spot", oid) or {}
            status = st.get("status") or r.get("status") or "SENT"
            # 同合约：字符串 "0" 是 truthy，必须取 max 而不是 or
            filled = max(to_float(st.get("executedQty")), to_float(r.get("executedQty")))
            spent = max(to_float(st.get("cummulativeQuoteQty")),
                        to_float(r.get("cummulativeQuoteQty")))
            avg = (spent / filled) if filled else 0.0
            # ⚠ 与合约分支(1506行)对齐：order_status 失败时会被吞成空字典 → filled=0，
            #   旧代码无条件 return True，把「查不到成交」当成功，下游不拦截、账目对不上。
            status_u = str(status).upper()
            if filled <= 0 and status_u not in ("NEW", "PARTIALLY_FILLED"):
                return False, oid, ("%s · 成交 0（订单状态与成交量不一致，已停止，"
                                    "请到币安核对 #%s）" % (status, oid))
            return True, oid, "%s · 成交 %.6f @ %.2f" % (status, filled, avg)

        return False, "-", "未知动作 %s" % kind
    except Exception as e:
        return False, "-", "失败：%s" % e


def execute(cfg, bnc, target_dir, expo, price, bar_date, sig_label,
            live, force=False, max_rounds=3, lock=True, resize=None,
            allow_stop_reentry=False):
    """对外入口：真实下单时先抢机器级锁，防止「定时任务 + 手动双击」并发下双倍单。

    btc_trade 自己的 main() 已经先抢了锁，那里传 lock=False；
    btc_monitor 的 --live 走这里，必须让它自己抢，否则定时任务和
    「一键下单.bat」同时跑就会各下一遍。
    """
    if not (live and lock):
        return _execute(cfg, bnc, target_dir, expo, price, bar_date, sig_label,
                        live, force=force, max_rounds=max_rounds, resize=resize,
                        allow_stop_reentry=allow_stop_reentry)
    got, owner = claim_lock()
    if not got:
        raise TradeLockBusy(owner)
    try:
        return _execute(cfg, bnc, target_dir, expo, price, bar_date, sig_label,
                        live, force=force, max_rounds=max_rounds, resize=resize,
                        allow_stop_reentry=allow_stop_reentry)
    finally:
        release_lock()


def sync_stop_order(cfg, bnc, snap, price):
    """
    把合约账户里的止损条件单对齐到「当前持仓 × 对应止损」（双向）。

    幂等，重复跑安全：
      · 空头持仓 → 恰好一张 BUY closePosition，触发价 = 成本 ×(1+short_stop)（向上取整）
      · 多头持仓 → 恰好一张 SELL closePosition，触发价 = 成本 ×(1-long_stop)（向下取整）
      · 空仓 / 该方向止损关闭 → 撤掉所有「触发即全平」的条件单
      · 已有那张价格差 < 0.3% 就不动，否则**先挂新、后撤旧**
      · 成本价暂时读不到（刚开仓）→ 一张都不动，只报警（绝不撤单裸奔）
      · 止损价已被击穿 → 直接市价平仓（等价于条件单触发）

    返回 (acts, notes, errors)。**errors 非空 = 止损保护没到位**，
    调用方必须据此判定本轮失败，不能当成「已对齐」。

    为什么要按「成本价」而不是现价：策略是固定止损（按成本价算固定百分比），
    不是移动止损。浮盈变大时止损价不会跟着抬，这一点邮件里也写明了。

    ⚠ closePosition=true → 触发时全平，不用管数量精度。
    ⚠ workingType 默认 MARK_PRICE（标记价格），抗插针；回测是按成交价判断的，
      所以极端行情下实盘可能比回测晚一点点触发。
    """
    b = cfg["binance"]
    ss = to_float(cfg["strategy"].get("short_stop"))
    ls = to_float(cfg["strategy"].get("long_stop"))
    acts, notes, errors = [], [], []

    orders = bnc.fut_open_orders()
    stops = [o for o in orders
             if o.get("type") in ("STOP_MARKET", "STOP")
             and str(o.get("closePosition")).lower() == "true"
             and str(o.get("algoStatus") or "").upper() not in DEAD_ALGO]

    # 浮点残值归零（与 build_actions 同口径）：平仓后交易所可能残留 -1e-17，
    # 不归零会被当成「有空头但成本价为 0」→ 每天误报「无止损保护」，
    # 或者给尘埃仓挂一张孤儿止损单。
    # 只有持仓非零时才读精度规则：空仓日常不额外打 exchangeInfo。
    amt = snap["fut_amt"]
    rule = None
    if amt != 0:
        rule = bnc.rules("fut")
        _step = to_float(rule.get("step"), 0.00001)
        if _step > 0 and abs(amt) <= _step * 0.5:
            amt = 0.0
    entry = snap["fut_entry"]

    def _cancel(o):
        """撤单。「订单不存在」= 已经撤掉/已触发，不算失败。

        算法条件单必须走 DELETE /fapi/v1/algoOrder，用 algoId；
        拿它去普通撤单接口会报 -2011。
        """
        oid = o.get("orderId")
        try:
            if o.get("_algo"):
                bnc.fut_cancel_algo(o.get("algoId") or oid)
            else:
                bnc.fut_cancel(oid)
        except Exception as e:
            _m = str(e)
            if "-2011" in _m or "-2013" in _m or "Unknown order" in _m:
                return False          # 本来就不在了
            raise

    # 按持仓方向确定止损参数：空头 BUY 平空、多头 SELL 平多。
    # closePosition=true 在触发时是「全平当前持仓」，方向配错会误平甚至变成加仓，
    # 所以空仓或该方向止损关闭时必须撤干净所有 closePosition 单。
    is_long = amt > 0
    close_side = "SELL" if is_long else "BUY"
    stop_pct = ls if is_long else ss
    side_cn = "卖出平多" if is_long else "买入平空"
    dir_cn = "多头" if is_long else "空头"
    if amt == 0 or stop_pct <= 0:
        for o in stops:
            _cancel(o)
            acts.append("撤销止损单 #%s（当前无持仓或该方向未启用止损）" % o["orderId"])
        return acts, notes, errors

    # 有持仓、但交易所还没返回成本价（刚开仓瞬间常见）→ 一张都不动，只报警，绝不撤单裸奔
    if entry <= 0:
        bad_side = [o for o in stops if str(o.get("side", "")).upper() != close_side]
        if stops:
            notes.append("⚠ 读到%s %+.6f 但成本价为 0（交易所尚未刷新）→ 保留现有 %d 张止损单，本轮不调整"
                         % (dir_cn, amt, len(stops)))
            errors.append("%s %+.6f 但成本价为 0，无法核对现有 %d 张止损单%s → 请稍后重跑或手动确认"
                          % (dir_cn, amt, len(stops),
                             "（其中 %d 张方向不是 %s，可能误加仓）" % (len(bad_side), close_side)
                             if bad_side else ""))
        else:
            errors.append("%s %+.6f 但成本价为 0，算不出止损价 → 当前【无止损保护】，请到币安手动挂"
                          % (dir_cn, amt))
        return acts, notes, errors

    want = entry * (1.0 - stop_pct) if is_long else entry * (1.0 + stop_pct)
    tick = to_float(rule.get("tick"), 0.1)
    # 空头向上、多头向下取整到 tickSize：宁可早一个 tick 止损，也不要差一档挂不上。
    want = (math.floor(want / tick) if is_long else math.ceil(want / tick)) * tick
    want_s = ("%.8f" % want).rstrip("0").rstrip(".")

    wt = str(b.get("stop_working_type") or "MARK_PRICE").upper()
    # 触发基准：条件单按 MARK_PRICE 触发时，判断「是否已击穿」也必须用标记价，
    # 否则会被一根插针骗着提前平仓（或反过来该平不平）。
    # CONTRACT_PRICE 必须取交易所【最新成交价】：旧的 else 分支用 to_float(price)
    # （= 昨日收盘价）判击穿，会条件单没触发就提前市价平仓并 immediate 重进，
    # 白付一轮手续费/滑点。取不到绝不回退昨收，写 errors 让本轮停下告警。
    if wt == "MARK_PRICE":
        basis, _bad = finite_float(snap.get("fut_mark"))
    else:
        basis, _bad = 0.0, True
        try:
            _tk = bnc._request("GET", bnc.fut, "/fapi/v1/ticker/price",
                               {"symbol": bnc.symbol})
            basis, _bad = finite_float(_tk.get("price") if isinstance(_tk, dict) else None)
        except Exception as e:
            errors.append("stop_working_type=CONTRACT_PRICE 取最新成交价失败：%s" % e)
        if _bad or basis <= 0:
            # 第46轮修：必须立即返回！否则会继续撤掉旧止损单或挂错新单，
            # 与「本轮不挂/不撤单」的承诺相反，可能把唯一有效保护撤掉。
            return acts, notes, errors
    breached = basis > 0 and (basis <= want if is_long else basis >= want)

    # 挑出「方向正确（BUY 平空）+ 触发价匹配」的那一张留下，其余算旧单。
    # 以前不校验 side：一张 SELL 的 closePosition 单挂在空头上是孤儿单，
    # 触发方向反了，会变成「平仓不成还加仓」。
    # ⚠ 若标记价已击穿止损价，这张单本就该触发（或已失效），不能再当「有效止损」
    #   直接 return —— 否则绕过下面的击穿平仓分支，仓位裸奔却报成功。
    keep, stale = None, []
    for o in stops:
        sp = to_float(o.get("stopPrice"))
        owt = str(o.get("workingType") or "").upper()
        # 触发基准也要匹配：配置从 MARK_PRICE 改成 CONTRACT_PRICE（或反之）后，
        # 旧单触发价一样但基准不同 → 以前会当成「止损单已在」永不替换。
        # 交易所没返回 workingType 字段时（空）按匹配处理，避免每天撤了重挂。
        if keep is None and not breached and str(o.get("side", "")).upper() == close_side \
                and (not owt or owt == str(wt).upper()) \
                and sp > 0 and abs(sp / want - 1.0) < 0.003:
            keep = o
        else:
            stale.append(o)

    if keep:
        notes.append("止损单已在：触发价 %s（#%s）" % (keep.get("stopPrice"), keep["orderId"]))
        for o in stale:
            _cancel(o)
            acts.append("撤销多余止损单 #%s（方向/触发价不匹配，触发价 %s）"
                        % (o["orderId"], o.get("stopPrice")))
        return acts, notes, errors

    # 止损价已经被击穿 → 这张单挂上去必然被 -2021（Order would immediately trigger）拒掉，
    # 而且它本来也救不了仓位。正确动作 = 立刻市价平仓，等价于止损单触发。
    if breached:
        q = abs(amt)
        qs = fmt_qty(q, rule["step"])
        if to_float(qs) <= 0:
            errors.append("止损价 %.2f 已被击穿（%s %.2f），但持仓 %.6f 按 stepSize %s 取整为 0，"
                          "无法自动平仓 → 请立即手动平仓"
                          % (want, wt, basis, q, rule["step"]))
            return acts, notes, errors
        # 击穿 = 等价止损触发，必须像真平仓一样确认「确实成交」，
        # 不能只看返回就记成功（曾有分支下单返回但 0 成交，仓位还在却报平掉）。
        # ⚠ filled 必须在 try 之前初始化：-2022 且仓位已空的分支不经过 try 内的赋值，
        #   旧代码直接落到下面的 `if 0 < filled < ...` 会抛 UnboundLocalError，
        #   被 _sync_stop 捕获后误报「止损对齐失败」，且跳过撤残留单 → 孤儿单留在账户。
        filled = 0.0
        try:
            r = bnc.futures_market_order(close_side, qs, reduce_only=True)
            oid = r.get("orderId", "-")
            # 第48轮修：同开仓成交确认，挡 NaN/Inf 穿透（否则误判全平并撤光止损）
            _r_filled, _b1 = finite_float(r.get("executedQty"))
            _r_avg, _b2 = finite_float(r.get("avgPrice"))
            _r_filled = 0.0 if _b1 else _r_filled
            _r_avg = 0.0 if _b2 else _r_avg
            _st = {}
            # 响应没有明确的成交量/均价时补查一次，确认真的成交
            if not (_r_filled > 0 and _r_avg > 0):
                try:
                    _st = bnc.order_status("futures", oid) or {}
                except Exception:
                    _st = {}
            _s_filled, _b3 = finite_float(_st.get("executedQty"))
            filled = max(0.0 if _b3 else _s_filled, _r_filled)
        except Exception as e:
            _m = str(e)
            if "-2022" in _m or "ReduceOnly" in _m:
                try:
                    _left = to_float(bnc.futures_position().get("amt"))
                except Exception:
                    _left = None
                if _left is not None and abs(_left) < 1e-9:
                    # -2022 但仓位已空（多半是止损单先触发平掉了）→ 目标已达成。
                    # filled 设为持仓量，让下面按「已平」走撤残留单分支。
                    oid = "-"
                    filled = abs(amt)
                else:
                    errors.append("止损击穿平仓被 -2022 拒绝且仓位仍在（%s）→ 请手动平仓"
                                  % ("%+.6f" % _left if _left is not None else "未知"))
                    return acts, notes, errors
            else:
                errors.append("止损击穿后市价平仓失败：%s → 请立即手动平仓！" % e)
                return acts, notes, errors
        # ⚠ 部分成交绝不能当全平！否则撤光止损后剩余仓位裸奔（比全不平更危险）。
        # filled 必须覆盖几乎全部持仓（留一个 step 的取整余量）才算平完。
        _need = abs(amt)
        if 0 < filled < _need - rule["step"]:
            errors.append("止损击穿后市价平仓只部分成交：成交 %.6f / 持仓 %.6f，"
                          "剩余 %.6f %s → 已【保留全部止损单】不撤，请立即手动平仓！"
                          % (filled, _need, _need - filled, dir_cn))
            return acts, notes, errors
        if filled <= 0:
            # 走到这里说明下单没抛异常但成交是 0，重读仓位确认
            try:
                _left = to_float(bnc.futures_position().get("amt"))
            except Exception:
                _left = None
            if not (_left is not None and abs(_left) < 1e-9):
                errors.append("止损击穿后市价平仓单 #%s 成交 0 且仓位仍在（%s）→ 请立即手动平仓！"
                              % (oid, "%+.6f" % _left if _left is not None else "未知"))
                return acts, notes, errors
        acts.append("⚠ 止损价 %.2f 已被击穿（%s %.2f）→ 已市价%s %s（#%s）"
                    % (want, wt, basis, side_cn, qs, oid))
        # 仓位平掉后，所有 closePosition 条件单都要撤干净（含 stale 旧单和
        # 那张方向/价格匹配的 keep 单）——否则残留单会在下次触发时空平或误伤。
        for o in stops:
            try:
                _cancel(o)
                acts.append("撤销残留止损单 #%s（击穿平仓后清理）" % o["orderId"])
            except Exception as e:
                # ⚠ 必须写 errors：仓位已平掉，残留的 BUY closePosition 单若没撤掉，
                #   下次重新开空后会在旧成本价误触发平仓。只记 notes 会让整轮报成功，
                #   用户以为干净了，实际留着一张孤儿单（同挂单失败/击穿平仓失败都写 errors）。
                errors.append("残留止损单 #%s 撤销失败（%s），请立即到币安手动撤销！"
                              % (o["orderId"], e))
        notes.append(("这等价于多头止损单触发；程序会锁仓等下次信号翻转才重新开多，并按新成本价挂止损。"
                      if is_long else
                      "这等价于止损单触发。若信号仍为空，程序按 immediate 口径在本开盘窗口立即重进并按新成本价挂止损。"))
        return acts, notes, errors

    # ⚠ 顺序必须是「先挂新、后撤旧」。
    #   反过来（旧代码）一旦新单被拒（-2021 / -4131 / 精度），旧单已经撤掉了，
    #   仓位当场变成无保护状态，而且这一轮还会被判定为成功。
    try:
        r = bnc.fut_stop_market(close_side, want_s, working_type=wt)
    except Exception as e:
        # 挂失败：旧单一张都不撤，保留残余保护，同时明确报错。
        if stale:
            errors.append("挂止损单失败（%s），已保留原有 %d 张止损单不动 → 请手动核对" % (e, len(stale)))
        else:
            errors.append("挂止损单失败（%s），当前【无止损保护】→ 请到币安手动挂 %.2f" % (e, want))
        return acts, notes, errors

    acts.append("挂止损单：%s · 触发价 %s · 市价 · %s（#%s）"
                % (side_cn, want_s, wt, r.get("algoId") or r.get("orderId")))
    for o in stale:
        try:
            gone = _cancel(o)
            if gone is False:
                # -2011/-2013：撤单时已经不在了 —— 多半是刚触发（可能平掉了仓位）
                # 或已被手动撤。新单已挂上，但旧单若触发过，仓位可能已变，
                # 必须提示人工核对，不能谎报「撤销成功」。
                notes.append("⚠ 旧止损单 #%s 撤单时已不存在（可能刚触发/已撤）；"
                             "新止损单已挂，但请核对仓位是否仍为预期（防止旧单触发已平仓、"
                             "新单变成空仓孤儿单）" % o["orderId"])
            else:
                acts.append("撤销旧止损单 #%s（触发价 %s，已不匹配）"
                            % (o["orderId"], o.get("stopPrice")))
        except Exception as e:
            # ⚠ 旧单撤不掉不能只记 notes（那样 errors 为空 → 本轮报成功、写 last_live_bar）：
            #   残留的 closePosition 旧单可能在错误价位触发（提前平仓），
            #   必须写 errors 让 _sync_stop 判失败并告警，提醒人工撤销。
            errors.append("旧止损单 #%s 撤销失败（%s）→ 请到币安手动撤销（新止损单已挂上）"
                          % (o["orderId"], e))
    return acts, notes, errors


def _execute(cfg, bnc, target_dir, expo, price, bar_date, sig_label,
             live, force=False, max_rounds=3, resize=None,
             allow_stop_reentry=False):
    """
    对账 → 下单 → 再对账，最多 max_rounds 轮，直到没有动作。
    返回 (ok, rounds_detail, final_snapshot)
    """
    tst = load_trade_state()
    # 用户手动平仓后的静默方向：只有「信号仍等于该方向」且非显式 force 时才拦截开仓；
    # 信号一旦变 0 / 反向（或手动 --live --force），立即清掉并在下次 save 落盘。
    _mfd_raw = tst.get("manual_flat_dir")
    _mfd_num = int(to_float(_mfd_raw, 0)) if _mfd_raw is not None else 0
    eff_mfd = _mfd_num if (_mfd_num and not force and _mfd_num == int(target_dir)) else None
    if _mfd_raw is not None and eff_mfd is None and live:
        tst.pop("manual_flat_dir", None)
    last_live_bar = tst.get("last_live_bar")
    log_rows = []
    rounds = []

    if live and not force and last_live_bar == bar_date:
        M.log("      提示：%s 这根日线之前已经执行过一次（%s），本次做对账补齐。"
              % (bar_date, tst.get("last_live_at") or "—"))

    # 止损价被击穿时 _sync_stop 会直接市价平仓；标记一下，让调用方重取快照，
    # 否则落盘的 last_fut_amt 还是平仓前的旧值（--status 会显示「还持有空头」）。
    stop_closed = {"v": False}
    # 「已对齐」退出时，最后一轮循环开头刚成功读过账户（含真实成本价），
    # 循环外不必再读一次。以前无条件重读，多出的这 2 个请求正是 2026-11-17
    # 真跑撞上 418 的地方 —— 仓位开好了，止损却因为多读一次而没挂成。
    aligned_break = {"v": False}
    # 持仓建档 / 归属权：脚本只认自己开出的仓。
    # 本轮是否实际改过仓位（开/平/反手/击穿平仓）——失败时据此决定是否清档：
    #   · 改过仓位却失败 = 半吊子回滚 → 必须清档，绝不留一个对不上的档；
    #   · 没改过仓位、仅止损挂失败 = 原建档仍成立 → 保留，下一轮好补挂止损。
    did_change_pos = {"v": False}

    def _step_size():
        return fut_step_size(bnc)

    def _clear_owned():
        tst.pop("owned_pos", None)
        tst.pop("last_manual_guard", None)

    def _sync_owned_registry(cur_snap, keep_reentry=False):
        """成功结束时登记/清档：有仓且止损就位 → 登记当前真实仓位；空仓 → 清档。

        keep_reentry：击穿平仓后本轮没生成重进动作时，上层已写 `reentry_due=True`
        要求下次运行补开；此时空仓清档不能顺手把这个标记清掉，否则次日 monitor
        看不到待补开标志、不再查账户 → 实盘长期空仓（与引擎 immediate 重进背离）。
        """
        if not live:
            return                      # 演练模式绝不改建档
        st = _step_size()
        amt = (cur_snap.get("fut_amt") or 0.0) if cur_snap else 0.0
        if abs(amt) <= st * 0.5:
            amt = 0.0
        if amt != 0:
            tst["owned_pos"] = make_owned_pos(cur_snap, bar_date)
            tst.pop("last_manual_guard", None)
            tst.pop("reentry_due", None)
            tst.pop("manual_flat_dir", None)
        else:
            _clear_owned()
            if not keep_reentry:
                tst.pop("reentry_due", None)

    def _sync_stop(snap):
        """
        仓位动作做完后再对齐止损单 —— 顺序不能反：先有仓位才有止损。
        只有 auto_stop_order=true 才做，默认关闭（手动挂单的人不需要程序碰条件单）。
        ⚠ 第45轮修：击穿多头止损后要改外层的 target_dir，必须声明 nonlocal；
          漏了会让 target_dir 变成局部变量，`int(target_dir)` 直接 UnboundLocalError，
          整个击穿处理（平仓确认/锁仓/告警/落盘）全部中断。
        """
        nonlocal target_dir
        # ⚠ 用 strict_bool：to_float("true") 返回默认 0.0 → 写成带引号的 "true" 会被
        #   静默当成关闭，开空不挂止损还不报错（config_problems 已认可 "true" 合法）。
        if not live or not M.strict_bool(cfg["binance"].get("auto_stop_order"),
                                         "binance.auto_stop_order", default=False):
            return True
        try:
            # 刚成交那一刻，positionRisk 有时还没带上 entryPrice（读到 0）。
            # 此时直接判定「无保护」会误报，所以等 2 秒重取一次快照再试。
            s_acts, s_notes, s_err = [], [], []
            for attempt in (1, 2):
                s_acts, s_notes, s_err = sync_stop_order(cfg, bnc, snap, price)
                if s_err and any("成本价为 0" in e for e in s_err) and attempt == 1:
                    time.sleep(2)
                    # 第48轮修：原地更新共享字典，不能只重绑局部 snap —— 否则外层
                    # _execute 仍见 fut_entry=0，owned_pos 建档成本价为 0、跳过漂移校验。
                    snap.update(snapshot(bnc, price))
                    continue
                break
        except Exception as e:
            M.log("      ✘ 止损单对齐失败：%s（请手动到币安挂/撤条件单）" % e)
            rounds.append({"round": "stop", "actions": [],
                           "notes": ["止损单对齐失败：%s" % e]})
            # 容错：发信失败不影响主流程，失败信息一定进邮件 + trade_run.log
            _amt = to_float(snap.get("fut_amt"), 0.0)
            _ss = to_float(cfg["strategy"].get("short_stop"))
            _ls = to_float(cfg["strategy"].get("long_stop"))
            _guide = ("→ 请立即到币安手动挂多头止损单（SELL closePosition，成本价 × %.2f）"
                      % (1 - _ls) if _amt > 0 else
                      "→ 请立即到币安手动挂空头止损单（BUY closePosition，成本价 × %.2f）"
                      % (1 + _ss))
            send_trade_alert(cfg, "stop_fail", "止损单对齐失败",
                             ["异常：%s" % e,
                              "持仓：合约 %+.6f @ %.2f" % (_amt, snap["fut_entry"]),
                              _guide],
                             bar_date)
            return False
        if any("已被击穿" in x for x in s_acts):
            stop_closed["v"] = True
            # 多头止损触发 → 锁仓等下次信号翻转（与回测引擎 long_stop 同口径）。
            # ⚠ 第44轮修：必须同时把 target_dir 置 0，否则 rd==1 的 acts 为空分支
            #   会用原 target_dir=+1 立即买回，锁仓形同虚设、次日又被 guard 平掉形成双杀。
            if to_float(snap.get("fut_amt"), 0) > 0:
                tst["long_stop_locked"] = True
                tst["long_stop_locked_sig"] = int(target_dir)
                target_dir = 0
            # 这不是失败，但属于「风控已经动过手」，必须让人知道
            send_trade_alert(cfg, "stop_triggered", "止损价被击穿，已市价平仓",
                             s_acts + ["持仓：合约 %+.6f @ %.2f"
                                       % (snap["fut_amt"], snap["fut_entry"])],
                             bar_date, level="warn")
        if s_acts or s_notes or s_err:
            M.log("      ── 止损单 ──")
            for x in s_acts:
                M.log("      · " + x)
            for x in s_notes:
                M.log("      " + x)
            for x in s_err:
                M.log("      ✘ " + x)
            rounds.append({"round": "stop",
                           "actions": [{"text": x} for x in s_acts],
                           "notes": list(s_notes) + ["✘ " + x for x in s_err]})
        # ⚠ errors 非空 = 止损保护没到位。以前这里被静默吞掉，整轮照样报成功、
        #   照样写 last_live_bar，用户以为一切正常，实际仓位是裸奔的。
        if s_err:
            send_trade_alert(cfg, "stop_fail", "止损单未就位（仓位可能无保护）",
                             s_err + ["持仓：合约 %+.6f @ %.2f"
                                      % (snap["fut_amt"], snap["fut_entry"])],
                             bar_date)
        return not s_err

    snap = None
    phase_gate_done = False
    for rd in range(1, max_rounds + 1):
        try:
            snap = snapshot(bnc, price)
        except Exception as e:
            # ⚠ 循环内的 snapshot 以前没有保护：第 1 轮动作执行完、第 2 轮读账户
            #   撞上 418/网络错误时，异常直接穿到 main 的顶层 except —— 只打一页
            #   traceback，不发告警、不写 trade_log、不落 state；刚开的仓没止损也没人通知。
            #   与循环外(#53)的处理保持一致：告警 + 留痕 + 返回失败。
            M.log("")
            M.log("      ✘ 第 %d 轮读账户失败：%s" % (rd, e))
            if rd == 1:
                M.log("      ⚠ 第 1 轮就读不到账户 → 本次没有下任何单（多半是网络/限流，稍后重跑即可）。")
            else:
                M.log("      ⚠ 前面轮次可能已下单 → 仓位可能已变、止损单可能未挂 → 请立即到币安核对！")
            if live:
                # 第45轮修：方向优先看本轮实际持仓，读不到时退回信号方向 target_dir
                # （rd>1 时 snap 还是上一轮旧快照，fut_amt=0 会被误判成空头指引）。
                _hint_dir = to_float(snap.get("fut_amt"), 0.0) or int(target_dir)
                send_trade_alert(
                    cfg, "stop_fail",
                    ("第 1 轮读账户失败，本次未下单" if rd == 1
                     else "第 %d 轮读账户失败（止损可能未挂）" % rd),
                    ["异常：%s" % e,
                     "已完成 %d 轮对账 / %d 个动作"
                     % (len(rounds), sum(len(r.get("actions", [])) for r in rounds)),
                     ("→ 本次未下任何单，稍后重跑即可。"
                      if rd == 1 else
                      "→ 请立即登录币安核对持仓与止损单；%s"
                      % ("若多头无止损，手动挂 SELL closePosition 成本价 × %.2f"
                         % (1 - to_float(cfg["strategy"].get("long_stop")))
                         if _hint_dir > 0 else
                         "若空头无止损，手动挂 BUY closePosition 成本价 × %.2f"
                         % (1 + to_float(cfg["strategy"].get("short_stop")))))],
                    bar_date)
            log_rows.append([M.fdt(), bar_date, sig_label, "snap_fail", "futures", "-",
                             "-", "%.2f" % price, "0.00", "-", "FAIL",
                             "第 %d 轮读账户失败（详见邮件 / trade_run.log）" % rd])
            append_trade_log(log_rows)
            tst["last_run"] = M.fdt()
            tst["last_bar"] = bar_date
            tst["last_error"] = "第 %d 轮读账户失败：%s" % (rd, e)
            # 前面轮次若已开/平仓后又读账户失败 = 半吊子回滚 → 清档，避免留对不上的档
            if did_change_pos["v"]:
                _clear_owned()
            save_trade_state(tst)
            return False, rounds + [{"round": rd, "actions": [],
                                     "notes": ["第 %d 轮读账户失败：%s" % (rd, e)]}], snap
        # 周期相位门控（第55轮修，与回测引擎 cycle_phase_at 同口径）：
        # 牛市 [底,顶) 不开新空、熊市不开新多；只拦新开仓方向，已有仓照常按自身
        # 止损 / EMA 离场。⚠ 必须按【真实账户持仓】判定，不能用引擎模拟持仓：
        # btc_trade.main 的 target_of 返回原始 sig[-1]，若账户空仓、处于牛市且
        # 原始信号为 -1，没有这道闸就会在牛市开新空（违背用户拍板的周期规则）。
        if rd == 1 and not phase_gate_done:
            phase_gate_done = True
            _ph = E.cycle_phase_date(bar_date)
            _st = _step_size()
            _amt = to_float(snap.get("fut_amt"), 0.0)
            _held = 1 if _amt > _st * 0.5 else (-1 if _amt < -_st * 0.5 else 0)
            _raw = int(target_dir)
            if _ph != 0 and ((_raw > 0 and _ph < 0) or (_raw < 0 and _ph > 0)):
                if _held == _raw:
                    M.log("      ✓ 周期相位门控：%s 已有%s头，按「只拦新开仓」维持，"
                          "等自身止损 / EMA 离场"
                          % ("牛市" if _ph > 0 else "熊市", "空" if _held < 0 else "多"))
                else:
                    M.log("      ⛔ 周期相位门控：%s 不开%s新仓，目标 %s → 空仓"
                          % ("牛市" if _ph > 0 else "熊市",
                             "空" if _raw < 0 else "多", sig_label))
                    target_dir = 0
                    eff_mfd = None
                    sig_label = M.sig_text(0)
        # 多头止损触发后的锁仓状态机（条件单由交易所实时触发，这里只管等信号翻转）。
        # ⚠ 同轮刚由 _sync_stop 击穿平多并写锁时 stop_closed["v"]=True 且 target_dir 已置 0，
        #   此时不能再调 guard（会拿 0 != locked_sig 误判「信号翻转」而立刻解锁）。
        if rd == 1 and live and not stop_closed["v"]:
            _td, _chg, _lk, _lsig, _note = long_stop_lock_guard(tst, target_dir)
            tst["long_stop_locked"], tst["long_stop_locked_sig"] = _lk, _lsig
            if _chg:
                target_dir = _td
                M.log("      " + _note)
                log_rows.append([M.fdt(), bar_date, sig_label, "long_stop_lock", "futures", "-",
                                 "-", "%.2f" % price, "0.00", "-", "OK" if not _lk else "WARN",
                                 _note])
                save_trade_state(tst)
        # 权益为 0 / 负数 = 账户空了或被强平，绝不能按「权益×敞口」去算仓位
        # （会算出 0 或负的目标，看起来像「已对齐」而静默通过）。
        if snap["equity"] <= 0:
            M.log("")
            M.log("      ✘ 账户权益为 %.2f USDT（USDT/现货/合约都没有余额）→ 无法计算目标仓位，停止。"
                  % snap["equity"])
            tst["last_run"] = M.fdt()
            tst["last_bar"] = bar_date
            tst["last_error"] = "账户权益为 0"
            # 账户已空（被强平/划走）→ 必无脚本仓位，清档
            _clear_owned()
            save_trade_state(tst)
            if live:
                send_trade_alert(cfg, "equity_zero", "账户权益为 0，无法下单",
                                 ["现货 %.6f / USDT %.2f / 合约钱包 %.2f"
                                  % (snap["spot_qty"], snap["usdt_total"], snap["fut_wallet"]),
                                  "→ 可能被强平或资金已全部划走，请到币安核对"],
                                 bar_date)
            return False, rounds + [{"round": rd, "actions": [],
                                     "notes": ["账户权益为 0，无法计算目标仓位"]}], snap
        # ========== 持仓归属守卫：脚本只认自己开出的仓（仅实盘生效）==========
        # 用户口径：
        #   ① 真实有仓、建档为空或不符 → 判定为你手动开/改的仓 → 不挂止损、不平仓、
        #      不反手，只报警（不清建档、不写 last_live_bar，记 last_manual_guard 供后续核对）。
        #   ② 真实空仓、且非止损/强平 → 判定为你手动平：清建档 + 记 manual_flat_dir，
        #      本段信号保持空仓不自动买回，等信号翻转自动恢复（或手动 --live --force 立即恢复）。
        #      ⚠ 例外：币安止损条件单触发 / 强平同样会让仓位变 0 —— 那是策略自己的风控离场，
        #      按 stop_reentry="immediate" 必须在本开盘窗口立即重进，绝不能误判成手动平仓后停摆。
        if rd == 1 and live:
            _step = _step_size()
            _real = snap["fut_amt"]
            if abs(_real) <= _step * 0.5:
                _real = 0.0
            _owned = tst.get("owned_pos")
            _guard = None
            _od = 0                 # 被手动平掉的那个方向（0 = 未知，见下方赋值）
            if _real != 0 and not owned_pos_matches(_owned, snap, _step):
                _guard = "manual_open"
            elif _real == 0 and (_owned or tst.get("last_manual_guard")):
                _guard = "manual_close"
            _external_close, _ext_lines = False, []
            if _guard == "manual_close" and _owned:
                try:
                    _external_close, _ext_lines = fut_external_close_evidence(bnc, _owned, cfg)
                except Exception as _e:
                    _ext_lines = ["外部平仓证据查询异常：%s" % _e]
                _od = int(to_float(_owned.get("dir"), 0))
                if (not _external_close and allow_stop_reentry and _od
                        and int(target_dir) == _od):
                    _external_close = True
                    _ext_lines.append("回测引擎该腿已在上一根触发止损、今日开盘重进（immediate 口径）")
            if _guard == "manual_close" and _external_close:
                # 止损/强平触发：清旧档，不 return —— 继续走下面的正常对账。
                _clear_owned()
                tst.pop("manual_flat_dir", None)
                if _od > 0:
                    # 多头止损触发：只有信号仍为多头时才锁仓等翻转；若信号已翻（如已转空），
                    # 按新信号正常执行，不能把新方向也锁死（第45轮修：旧代码写 locked_sig=target_dir，
                    # 信号已翻时会写成 -1，次日 guard 见 td==-1 继续锁仓，整段空头趋势都不开空）。
                    if int(target_dir) == _od:
                        tst["long_stop_locked"] = True
                        tst["long_stop_locked_sig"] = _od
                        target_dir = 0
                        msg = "脚本的多头止损单触发/强平已平仓 → 锁仓等下次信号翻转再开多"
                    else:
                        msg = "脚本的多头止损单触发/强平已平仓，信号已翻转 → 按新信号正常执行"
                else:
                    msg = ("脚本的止损单触发/强平已平仓（非手动平仓）→ 按策略 immediate 口径在本开盘窗口立即重进")
                M.log("")
                M.log("      ↻ " + msg)
                for _x in _ext_lines:
                    M.log("         " + _x)
                send_trade_alert(cfg, "stop_reentry",
                                 "止损触发平仓，" + ("锁仓等信号翻转" if (tst.get("long_stop_locked") and _od > 0) else "按信号正常执行"),
                                 [msg] + list(_ext_lines), bar_date, level="warn")
                log_rows.append([M.fdt(), bar_date, sig_label, "stop_reentry", "futures",
                                 "-", "-", "%.2f" % price, "0.00", "-", "WARN", msg])
                rounds.append({"round": "reentry",
                               "actions": [{"text": "↻ " + msg}], "notes": list(_ext_lines)})
            elif _guard:
                if _guard == "manual_close":
                    _clear_owned()
                    # ⚠ 静默方向必须是「被手动平掉的那个方向」(_od)，不是新的目标方向。
                    #   旧代码写 target_dir：如果你平掉的是空头、而信号当天已经翻成多头，
                    #   它会把 manual_flat_dir 写成 +1 → build_actions 看到「信号仍等于该方向」
                    #   → 整整一段多头趋势都不开仓（要等信号再翻一次才恢复），白丢一整段行情；
                    #   而且「本段信号保持空仓」的语义应该是「不把刚被你平掉的那个方向买回来」。
                    #   正确语义：静默期只覆盖被手动平掉的方向；信号已翻到别的方向 → 正常建新仓。
                    #   _od 未知（建档没有 dir）时退回旧行为（拦当前目标方向），宁可保守。
                    eff_mfd = int(_od) if _od else (int(target_dir) if target_dir else None)
                    if eff_mfd:
                        tst["manual_flat_dir"] = eff_mfd
                    else:
                        tst.pop("manual_flat_dir", None)
                    tst["last_run"] = M.fdt()
                    tst["last_bar"] = bar_date
                    tst["last_fut_amt"] = 0.0
                    save_trade_state(tst)
                    msg = ("检测到真实空仓、且非止损/强平触发 → 判定为你手动平仓；"
                           "已清除建档，本段信号保持空仓不自动买回（信号翻转后自动恢复）。")
                    title = "检测到手动平仓（已清建档，信号翻转前不自动补回）"
                    lines = [msg,
                             "想立即按当前信号恢复：手动跑 python btc_trade.py --live --force",
                             "（日常 cron 在下次信号方向变化时会自动重新建仓）"]
                else:
                    tst["last_manual_guard"] = M.fdt()
                    tst.pop("reentry_due", None)
                    tst["last_run"] = M.fdt()
                    tst["last_bar"] = bar_date
                    save_trade_state(tst)
                    msg = ("检测到真实有仓、但脚本建档为空或不符 → 判定为你手动开/改的仓；"
                           "脚本不挂止损、不平仓、不反手，只报警。")
                    title = "检测到手动开/改仓（脚本不介入，只报警）"
                    lines = [msg,
                             "真实持仓：合约 %+.6f @ %.2f"
                             % (snap["fut_amt"], snap.get("fut_entry") or 0.0),
                             "脚本建档：%s" % (_owned or "空"),
                             "→ 请自行核对仓位与止损；若要交回脚本管理，请先恢复仓位/止损与脚本口径一致。"]
                M.log("")
                M.log("      ⚠ " + msg)
                send_trade_alert(cfg, "manual_position", title, lines, bar_date)
                log_rows.append([M.fdt(), bar_date, sig_label, "manual_guard", "futures", "-",
                                 "-", "%.2f" % price, "0.00", "-", "WARN", msg])
                append_trade_log(log_rows)
                rounds.append({"round": "guard", "actions": [{"text": "⚠ " + msg}],
                               "notes": lines, "guard": True})
                return True, rounds, snap
        acts, notes = build_actions(cfg, bnc, snap, target_dir, expo, sig_label,
                                    resize=resize, manual_flat_dir=eff_mfd)

        M.log("")
        M.log("      ── 第 %d 轮对账 ──" % rd)
        M.log("      现货 %.6f %s（%.2f USDT）· USDT 可用 %.2f · 合约 %s（浮盈 %+.2f）"
              % (snap["spot_qty"], bnc.base, snap["spot_val"],
                 snap["usdt_free"],
                 ("+" if snap["fut_amt"] > 0 else "") + _num(snap["fut_amt"]),
                 snap["fut_upnl"]))
        M.log("      账户权益 %.2f USDT" % snap["equity"])
        # 「交易所最小下单」和「目标占用保证金」每轮都一样，只打第 1 轮，减少噪音
        _NOISE = ("交易所最小下单", "目标占用保证金")
        for nt in notes:
            if rd > 1 and nt.startswith(_NOISE):
                continue
            M.log("      " + nt)

        if not acts:
            M.log("      ✔ 已对齐，本轮无需下单")
            rounds.append({"round": rd, "actions": [], "notes": notes})
            if rd == 1:
                ok_stop = _sync_stop(snap)
                _need_re = False
                if stop_closed["v"]:
                    # _sync_stop 刚把「已击穿止损价」的仓位市价平掉。stop_reentry="immediate"
                    # 要求在本开盘窗口立即重进（信号仍非空时）——以前这里直接返回空仓并清档，
                    # 而引擎在已收盘 K 线上未必记了这笔止损 → entry_date 不变 → 之后再也不会重进。
                    stop_closed["v"] = False
                    did_change_pos["v"] = True
                    try:
                        snap = snapshot(bnc, price)
                    except Exception as e:
                        M.log("      ✘ 止损击穿平仓后补读账户失败：%s" % e)
                        snap["fut_amt"] = 0.0
                        tst["last_run"] = M.fdt()
                        tst["last_bar"] = bar_date
                        tst["last_error"] = "止损击穿平仓后补读账户失败：%s" % e
                        _clear_owned()
                        tst["reentry_due"] = True
                        save_trade_state(tst)
                        append_trade_log(log_rows)
                        send_trade_alert(cfg, "stop_fail", "止损击穿平仓后补读账户失败，待补重进",
                                         ["异常：%s" % e,
                                          "旧仓已按止损平掉；已记 reentry_due，下次运行会补开"],
                                         bar_date)
                        return False, rounds, snap
                    if ok_stop and target_dir != 0:
                        acts, notes = build_actions(cfg, bnc, snap, target_dir, expo,
                                                    sig_label, resize=resize,
                                                    manual_flat_dir=eff_mfd)
                        if acts:
                            _need_re = True
                            M.log("      ↻ 止损击穿平仓后信号仍为非空，按 immediate 口径立即重进：")
                            rounds.append({"round": "reentry",
                                           "actions": [{"text": "↻ 止损击穿平仓后按信号立即重进"}],
                                           "notes": []})
                        else:
                            # 想重进但本轮没生成动作（如保证金不足）→ 挂 reentry_due 下轮补开
                            tst["reentry_due"] = True
                if not _need_re:
                    # 即使没有任何动作也要刷新状态：否则「每天持仓不动」时
                    # last_run / last_bar 永远停在很久以前，--status 会误报成「很久没跑」。
                    tst["last_run"] = M.fdt()
                    tst["last_bar"] = bar_date
                    tst["last_signal"] = sig_label
                    tst["last_target_dir"] = target_dir
                    tst["last_expo"] = expo
                    tst["last_equity"] = snap["equity"]
                    tst["last_spot_qty"] = snap["spot_qty"]
                    tst["last_fut_amt"] = snap["fut_amt"]
                    tst["last_rounds"] = len(rounds)
                    if not ok_stop:
                        # 仓位对齐了，但止损没挂上 → 不能报成功，否则用户以为有保护。
                        tst["last_error"] = "仓位已对齐，但止损单未就位（见日志/邮件）"
                        log_rows.append([M.fdt(), bar_date, sig_label, "stop_alert",
                                         "futures", "-", "-", "%.2f" % price, "0.00",
                                         "-", "FAIL",
                                         "止损单未就位（详见邮件 / trade_run.log）"])
                        append_trade_log(log_rows)
                        save_trade_state(tst)
                        return False, rounds, snap
                    # 对齐且止损就位 = 本次运行完全成功 → 清掉上一次的 last_error，
                    # 否则失败记录会永远挂着（--status 一直显示旧错误，且自动重试闸会天天触发）。
                    # ⚠ 演练模式绝不清除：演练没下过单，抹掉上次真实失败标记会让
                    #   monitor 的省权重闸（_trade_state_needs_account）不再触发，
                    #   半吊子仓位 / 没挂上的止损从此无人补。只有真实成功才清。
                    if live:
                        tst.pop("last_error", None)
                    # 持仓归属：仅「仓位已对齐 + 止损挂妥」后才登记建档；空仓则清档。
                    # 若刚写了 reentry_due（击穿平仓后本轮无法重进），必须保留该标记。
                    _sync_owned_registry(snap, keep_reentry=bool(tst.get("reentry_due")))
                    save_trade_state(tst)
                    return True, rounds, snap
            else:
                # 第 2 轮及以后才对齐（典型：第 1 轮刚开完仓）：本轮 snap 已是成交后
                # 的最新状态（含成本价），标记一下让循环外直接复用，不再多读账户。
                aligned_break["v"] = True
                break

        M.log("      待执行 %d 个动作：" % len(acts))
        for a in acts:
            M.log("        · " + a["text"])

        if not live:
            M.log("      （演练模式，不执行）")
            rounds.append({"round": rd, "actions": acts, "notes": notes})
            return True, rounds, snap

        for a in acts:
            M.log("      → 执行：" + a["text"])
            ok, oid, detail = run_action(bnc, a, cfg)
            M.log(("        ✔ " if ok else "        ✘ ") + detail)
            # 记录本轮是否真正改过仓位（供失败路径判定是否清档）
            if ok and a["kind"] in ("fut_open", "fut_add", "fut_close", "fut_reduce",
                                    "spot_buy", "spot_sell_all", "spot_reduce"):
                did_change_pos["v"] = True
            log_rows.append([M.fdt(), bar_date, sig_label, a["kind"],
                             a["market"], a["side"], a["qty_str"],
                             "%.2f" % price, "%.2f" % a["notional"],
                             str(oid), "OK" if ok else "FAIL", detail])
            if not ok:
                append_trade_log(log_rows)
                M.log("      ✘ 有动作失败，立即停止（避免半个仓位）。请检查后重跑。")
                # 失败也要落一次状态：否则 --status 会一直显示「上次运行」是很久以前，
                # 让人误以为脚本没跑。last_live_bar 故意不写 —— 这一根没执行成功。
                tst["last_run"] = M.fdt()
                tst["last_bar"] = bar_date
                tst["last_error"] = "%s 失败：%s" % (a["kind"], detail)
                # 动作失败 = 可能只做了一半 → 回滚清档（平/反手/开仓都可能留下半吊子仓位）
                if did_change_pos["v"] or a["kind"] in ("fut_close", "fut_reduce", "fut_open", "fut_add"):
                    _clear_owned()
                save_trade_state(tst)
                # 容错 + 通知：下单/平仓失败一律推邮件（同一天同类只发一封）
                _is_close = a["kind"] in ("fut_close", "fut_reduce", "blocked",
                                          "spot_sell_all", "spot_reduce")
                send_trade_alert(
                    cfg,
                    "close_fail" if _is_close else "order_fail",
                    "平仓失败（仓位可能未对齐）" if _is_close else "下单失败",
                    ["动作：%s" % a["text"],
                     "原因：%s" % detail,
                     "当前持仓：现货 %.6f / 合约 %+.6f @ %.2f"
                     % (snap["spot_qty"], snap["fut_amt"], snap["fut_entry"]),
                     "已停止后续动作，避免只做了一半。请到币安核对后重跑。"],
                    bar_date)
                return False, rounds + [{"round": rd, "actions": acts, "notes": notes,
                                         "failed": detail}], snap

        rounds.append({"round": rd, "actions": acts, "notes": notes})
        if rd < max_rounds:
            M.log("      等待 2 秒后重新对账 ...")
            time.sleep(2)

    # 最后一轮还有动作，有两种可能：
    #   ① 真的没做完（资金/精度卡住）→ 未收敛，要报失败
    #   ② 其实做完了，只是 max_rounds 用尽、没机会再对账 → 不该误报
    # 补一次**只读**对账来区分。失败就保持原判断（宁可报未收敛，也不假装成功）。
    if acts:
        try:
            snap_chk = snapshot(bnc, price)
            acts_chk, _ = build_actions(cfg, bnc, snap_chk, target_dir, expo,
                                        sig_label, resize=resize, manual_flat_dir=eff_mfd)
            if not acts_chk:
                acts = []
        except Exception:
            pass
    converged = not acts
    if not converged:
        M.log("      ⚠ 已跑满 %d 轮仍有未完成动作（最后一轮 %d 个），请重跑或手工检查。"
              % (max_rounds, len(acts)))
        if live:
            send_trade_alert(cfg, "not_converged", "仓位未对齐（跑满轮数仍有动作）",
                             ["剩余动作 %d 个：" % len(acts)]
                             + ["· " + a["text"] for a in acts[:6]]
                             + ["当前持仓：现货 %.6f / 合约 %+.6f @ %.2f"
                                % (snap["spot_qty"], snap["fut_amt"], snap["fut_entry"]),
                                "→ 请重跑，或到币安手动对齐"],
                             bar_date)

    # ⚠ 挂止损必须知道「真实持仓 + 成本价」。若本轮是「已对齐」退出（aligned_break），
    #   最后一轮循环开头刚成功 snapshot 过，直接复用 —— 省掉 2 个请求，也避开
    #   2026-11-17 那种「开完仓、多读一次就撞 418、止损没挂成」的裸奔。
    #   跑满轮数仍有动作时才需要重读；此刻若 API 断了，仍按下面的补丁兜住告警。
    if not aligned_break["v"]:
        try:
            snap = snapshot(bnc, price)
        except Exception as e:
            M.log("")
            M.log("      ✘ 下单后读账户失败：%s" % e)
            M.log("      ⚠ 仓位可能已开/已平，但止损单尚未挂 → 请立即到币安核对！")
            if live:
                _hint_dir2 = int(target_dir)
                send_trade_alert(
                    cfg, "stop_fail", "下单后读账户失败，止损可能未挂（仓位可能裸奔）",
                    ["异常：%s" % e,
                     "已完成 %d 轮对账 / %d 个动作"
                     % (len(rounds), sum(len(r.get("actions", [])) for r in rounds)),
                     "→ 请立即登录币安核对持仓与止损单；%s"
                     % ("若多头无止损，手动挂 SELL closePosition 成本价 × %.2f"
                        % (1 - to_float(cfg["strategy"].get("long_stop")))
                        if _hint_dir2 > 0 else
                        "若空头无止损，手动挂 BUY closePosition 成本价 × %.2f"
                        % (1 + to_float(cfg["strategy"].get("short_stop"))))],
                    bar_date)
            log_rows.append([M.fdt(), bar_date, sig_label, "stop_alert", "futures", "-",
                             "-", "%.2f" % price, "0.00", "-", "FAIL",
                             "下单后读账户失败，止损可能未挂（详见邮件 / trade_run.log）"])
            append_trade_log(log_rows)
            tst["last_run"] = M.fdt()
            tst["last_bar"] = bar_date
            tst["last_error"] = "下单后读账户失败，止损可能未挂：%s" % e
            # 仓位可能已开/已平但读不到 → 回滚清档，宁可下一轮重新核对也不留错误建档
            if did_change_pos["v"]:
                _clear_owned()
            save_trade_state(tst)
            # 绝不写 last_live_bar —— 这一根没真正搞定，重跑还会继续补挂止损
            return False, rounds + [{"round": "stop", "actions": [],
                                     "notes": ["下单后读账户失败，止损可能未挂（仓位可能裸奔）"]}], snap
    ok_stop = _sync_stop(snap)
    if not ok_stop:
        # 止损单没就位也要在 csv 里留一行 FAIL，否则事后只看成交明细
        # 会以为「这笔完全没问题」，而实际仓位当时是没保护的。
        log_rows.append([M.fdt(), bar_date, sig_label, "stop_alert", "futures", "-",
                         "-", "%.2f" % price, "0.00", "-", "FAIL",
                         "止损单未就位（详见邮件 / trade_run.log）"])
    append_trade_log(log_rows)
    _post_stop_flat = False
    if stop_closed["v"]:
        _post_stop_flat = True
        try:
            snap = snapshot(bnc, price)
        except Exception as e:
            M.log("      ⚠ 止损平仓后补读账户失败：%s（继续用旧快照）" % e)
            snap["fut_amt"] = 0.0

    if live and converged and ok_stop:
        tst["last_live_bar"] = bar_date
        tst["last_live_at"] = M.fdt()
        # 本次成功 → 清掉上次失败记录（否则 last_error 永远挂着，--status 误报、
        # 自动重试闸天天触发去查账户）。
        tst.pop("last_error", None)
        # 只有「开仓成功 + 止损挂妥」后才登记建档；空仓则清档。
        _sync_owned_registry(snap)
        if _post_stop_flat and target_dir != 0 and abs(snap.get("fut_amt") or 0.0) < 1e-6:
            # 循环外止损击穿平仓后尚未重进 → 挂 reentry_due，让 monitor 下次必查账户补开
            tst["reentry_due"] = True
    elif live and converged and not ok_stop:
        # 仓位 OK 但止损没就位：不写 last_live_bar（否则同一天重跑只会提示「已执行过」），
        # 留 last_error 让 --status 和邮件一眼看到「还没真正搞定」。
        tst["last_error"] = "仓位已对齐，但止损单未就位（见日志/邮件）"
        if did_change_pos["v"]:
            _clear_owned()
    elif live and not converged:
        # ⚠ 没收敛时**绝不能**记 last_live_bar：否则下次同一天重跑只会提示
        #   「这根之前已经执行过」，用户以为已搞定就不补了 → 仓位长期不对齐。
        #   留 last_error 让人一眼看出「上次没跑完」。
        tst["last_error"] = "跑满 %d 轮未收敛，仓位未完全对齐" % max_rounds
        if did_change_pos["v"]:
            _clear_owned()
    tst["last_run"] = M.fdt()
    tst["last_bar"] = bar_date
    tst["last_signal"] = sig_label
    tst["last_target_dir"] = target_dir
    tst["last_expo"] = expo
    tst["last_equity"] = snap["equity"]
    tst["last_spot_qty"] = snap["spot_qty"]
    tst["last_fut_amt"] = snap["fut_amt"]
    tst["last_rounds"] = len(rounds)
    save_trade_state(tst)
    # 仓位收敛 ≠ 一切就绪：止损单没挂上也算失败（否则调用方按 ok=True 继续往下走）。
    return (converged and ok_stop), rounds, snap


def preview(cfg, bnc, target_dir, expo, price, sig_label, resize=None, snap=None):
    """
    只读预览：读账户 → 算出「该做什么」，不下单。
    给 btc_monitor 的邮件「执行计划」板块复用，保证**邮件里写的 = 实际会做的**。
    snap 可传入已读好的快照，避免同一次运行里重复读账户（省 API 权重）。
    """
    if snap is None:
        snap = snapshot(bnc, price)
    _tst = load_trade_state() or {}
    _mfd = _tst.get("manual_flat_dir")
    if _mfd and int(to_float(_mfd)) != int(target_dir):
        _mfd = None
    # 第44轮修：邮件执行计划必须应用多头止损锁仓态，否则邮件写「买入开多」，
    # 而 execute 经 long_stop_lock_guard 实际保持空仓，邮件与实盘分叉。
    _td, _chg, _lk, _lsig, _note = long_stop_lock_guard(_tst, target_dir)
    acts, notes = build_actions(cfg, bnc, snap, _td, expo, sig_label, resize=resize,
                                manual_flat_dir=_mfd)
    if _note:
        notes.insert(0, _note)
    return snap, acts, notes


# ==============================================================================
# 5. 主流程
# ==============================================================================
def show_status(cfg, bnc, bar_date, sig_label, target_dir, expo, price):
    snap = snapshot(bnc, price)
    M.log("")
    M.log("【账户快照】")
    _ph_s = E.cycle_phase_date(bar_date)
    M.log("  周期相位：%s（顶=减半+%d月、底=减半−%d月；只拦新开仓）"
          % ("牛市 [底,顶) 只做多" if _ph_s > 0 else "熊市 [顶,底) 只做空",
             E.CYCLE_HALF_MONTHS, E.CYCLE_HALF_MONTHS))
    M.log("  连接：%s" % bnc.endpoint_label())
    # 双腿走合约时不显示现货（账户里本来就没有），免得每次都说「现货 0」
    if not E.LONG_ON_FUT or snap["spot_qty"] > 0 or snap["usdt_total"] > 0:
        M.log("  现货 %-6s %.8f（市值 %.2f USDT，可用 %.8f）"
              % (bnc.base, snap["spot_qty"], snap["spot_val"], snap["spot_free"]))
        M.log("  USDT          可用 %.2f / 合计 %.2f"
              % (snap["usdt_free"], snap["usdt_total"]))
    if snap["fut_amt"]:
        # 全仓时 positionRisk.isolatedMargin 恒为 0，直接显示会变成「保证金 0.00」，
        # 和同屏的「占用保证金 ≈ 3508 U」自相矛盾。展示口径改成 名义÷杠杆；
        # build_actions 里的 released 计算仍用原字段（那里要区分是否已含浮盈）。
        _show_margin = snap["fut_margin"]
        if E.MARGIN_TYPE == "CROSSED" or _show_margin <= 0:
            _show_margin = (abs(snap["fut_amt"]) * snap["fut_entry"]
                            / (snap["fut_lev"] or 1))
        M.log("  合约 %-6s %+.3f @ %.2f · 浮盈 %+.2f · %d× %s · 保证金 %.2f · 强平价 %.2f"
              % (bnc.symbol, snap["fut_amt"], snap["fut_entry"], snap["fut_upnl"],
                 snap["fut_lev"] or 0, E.MARGIN_CN, _show_margin, snap["fut_liq"]))
        # 交易所实际保证金模式 vs 配置：不符时逐仓强平价更近、更易爆仓，必须让人看见
        _iso = snap.get("fut_isolated")
        if _iso is not None:
            _want_iso = (E.MARGIN_TYPE == "ISOLATED")
            if _iso != _want_iso:
                M.log("  ⚠⚠ 保证金模式错配：交易所实际是【%s】，但配置 margin_type=%s（程序按此算仓位）。"
                      "逐仓爆仓线更近、更易强平，请立刻核对并在币安改回一致！"
                      % ("逐仓" if _iso else "全仓", E.MARGIN_TYPE))
            else:
                M.log("  保证金模式（交易所实况）：%s ✓" % ("逐仓" if _iso else "全仓"))
    else:
        M.log("  合约 %-6s 无持仓" % bnc.symbol)
    # 止损价：查看账户时也直接看得到，不用翻邮件（空头 BUY 平空 / 多头 SELL 平多）
    _ss = to_float(cfg["strategy"].get("short_stop"))
    _ls = to_float(cfg["strategy"].get("long_stop"))
    if _ss > 0 and snap["fut_amt"] < 0 and snap["fut_entry"] > 0:
        M.log("  空头止损价 %.2f（成本价 × %.2f，逆行 %.0f%% 市价买回）"
              % (snap["fut_entry"] * (1 + _ss), 1 + _ss, _ss * 100))
    if _ls > 0 and snap["fut_amt"] > 0 and snap["fut_entry"] > 0:
        M.log("  多头止损价 %.2f（成本价 × %.2f，逆行 %.0f%% 市价卖出，等信号翻转再开）"
              % (snap["fut_entry"] * (1 - _ls), 1 - _ls, _ls * 100))
    # 交易所上**真实挂着**的条件单。理论止损价和实际挂单可能不一致
    # （手动挂错 / 改单失败 / 旧单没撤干净），只读查看时必须能看出来。
    try:
        # 与 sync_stop_order 同一套口径：非活跃 algo 状态 / 方向与持仓不匹配的单
        # 都不提供保护（SELL closePosition 挂在空头上触发方向反了）。
        # 否则 --status 会把已失效/方向错的单显示成「已挂止损单」，人工验收误判。
        # 第44轮修：空仓时必须显示**所有**残留 closePosition 单（孤儿单），
        # 否则多头止损后撤单失败留下的 SELL 单被隐藏，下次开空会被提前平仓。
        _want_side = ("SELL" if snap["fut_amt"] > 0 else
                      ("BUY" if snap["fut_amt"] < 0 else None))
        _live_stops = [o for o in bnc.fut_open_orders()
                       if o.get("type") in ("STOP_MARKET", "STOP")
                       and str(o.get("closePosition")).lower() == "true"
                       and str(o.get("algoStatus") or "").upper() not in DEAD_ALGO
                       and (_want_side is None
                            or str(o.get("side") or "").upper() == _want_side)]
    except Exception as e:
        _live_stops = None
        M.log("  已挂止损单：读取失败（%s）" % e)
    if _live_stops is not None:
        if _live_stops:
            if _want_side is None:
                M.log("  ⚠ 当前空仓但仍有 %d 张 closePosition 条件单（孤儿单，下次开仓可能被误平）→ 下轮 --live 会自动撤干净："
                      % len(_live_stops))
            for o in _live_stops:
                M.log("  已挂止损单 #%s：%s · 触发价 %s · %s"
                      % (o.get("orderId"), o.get("side"), o.get("stopPrice"),
                         o.get("workingType") or "—"))
        else:
            _warn = ("  ⚠ 多头当前无止损保护！" if (snap["fut_amt"] > 0 and _ls > 0)
                     else ("  ⚠ 空头当前无止损保护！" if (snap["fut_amt"] < 0 and _ss > 0) else ""))
            M.log("  已挂止损单：无%s" % _warn)
    M.log("  账户权益 %.2f USDT · 合约可用保证金 %.2f" % (snap["equity"], snap["available"]))
    # 持仓归属建档：脚本只认自己开出的仓。展示建档与真实仓位是否相符，方便人工验收。
    _tst_s = load_trade_state() or {}
    _owned = _tst_s.get("owned_pos")
    _step = fut_step_size(bnc)
    _real = snap["fut_amt"]
    if abs(_real) <= _step * 0.5:
        _real = 0.0
    if _owned:
        _ok = owned_pos_matches(_owned, snap, _step)
        M.log("  脚本建档：%+.6f @ %.2f（%s，%s）→ 与真实仓位%s"
              % (to_float(_owned.get("amt")), to_float(_owned.get("entry")),
                 _owned.get("bar_date") or "—", _owned.get("at") or "—",
                 "相符 ✓" if _ok else "不符 ✘（判定为手动开/改仓，脚本不介入）"))
        if not _ok:
            M.log("  ⚠ 真实仓位与建档不符 → 下次真实下单时只报警，不挂止损、不平仓、不反手。")
    elif _real != 0:
        M.log("  脚本建档：空（真实有仓 %+.6f，未建档 → 判定为手动开仓，脚本不介入）" % _real)
    else:
        M.log("  脚本建档：空（真实空仓）")
    if _tst_s.get("manual_flat_dir"):
        M.log("  ⏸ 手动平仓静默中（方向 %s）：信号翻转前不自动买回，或手动 --live --force 恢复"
              % ("空" if to_float(_tst_s.get("manual_flat_dir")) < 0 else "多"))
    if _tst_s.get("reentry_due"):
        M.log("  ↻ 有待执行的止损重进（reentry_due）：下次运行将按当前信号补开")
    M.log("")
    M.log("【策略目标】")
    M.log("  最新已收盘日线 %s · 收盘 %.2f" % (bar_date, price))
    M.log("  信号：%s · 敞口 %.2f× → 今天若进场，名义 %.2f USDT"
          % (sig_label, expo, snap["equity"] * expo))
    _resize = M.strict_bool(cfg["binance"].get("resize_on_drift"),
                            "binance.resize_on_drift", default=False)
    _holding = (snap["spot_qty"] > 0) or (snap["fut_amt"] != 0)
    if _holding and not _resize:
        M.log("  持仓期间不调仓：沿用进场时的名义（回测口径）。"
              "要让每天都对齐敞口，把 binance.resize_on_drift 改成 true。")
    _sf_now = M.short_size_factor(cfg["binance"]["leverage"], expo)
    if target_dir > 0 and E.LONG_ON_FUT:
        M.log("  目标：合约多头 %.3f %s（当前 %+.3f）· 占用保证金 ≈ %.2f USDT"
              % (snap["equity"] * expo * _sf_now / price, bnc.symbol, snap["fut_amt"],
                 snap["equity"] * expo * _sf_now / max(to_float(cfg["binance"].get("leverage"), 1), 1)))
    elif target_dir > 0:
        M.log("  目标：现货持有 %.6f %s（当前 %.6f）"
              % (snap["equity"] * expo / price, bnc.base, snap["spot_qty"]))
    elif target_dir < 0:
        M.log("  目标：合约空头 %.3f %s（当前 %+.3f）· 占用保证金 ≈ %.2f USDT"
              % (snap["equity"] * expo * _sf_now / price, bnc.symbol, snap["fut_amt"],
                 snap["equity"] * expo * _sf_now / max(to_float(cfg["binance"].get("leverage"), 1), 1)))
    else:
        M.log("  目标：空仓（当前现货 %.6f / 合约 %+.3f）"
              % (snap["spot_qty"], snap["fut_amt"]))
    return snap


def main():
    argv = sys.argv[1:]
    # ⚠ 未知参数必须报错退出：--testnet=1 / --no-trad 这类拼写会静默失效，
    #   导致「以为在测试网/以为禁止下单」实际连主网真下单。
    _known = {"--live", "--force", "--status", "--testnet", "--no-trade",
              "--rebalance", "--refresh"}
    _bad = M._unknown_args(argv, _known)
    if _bad:
        M.log("✘ 无法识别的参数：%s" % " ".join(_bad))
        M.log("  可用参数：--live --force --status --testnet --no-trade --rebalance --refresh")
        return 2
    live_flag = "--live" in argv
    force = "--force" in argv
    status_only = "--status" in argv
    testnet_override = True if "--testnet" in argv else None
    # --no-trade：显式禁止下单，最高优先级（和 btc_monitor.py 的硬保险一致）。
    # 以前这里没解析，跑 --live --no-trade 会真下单，与用户意图相反。
    no_trade = "--no-trade" in argv
    if no_trade:
        live_flag = False
    # --rebalance：**一次性**把持仓名义对齐到「今日权益 × 今日敞口」。
    # 只用于「改了 vt / 敞口上限之后，把旧仓位拉到新目标」这种一次性动作。
    # 千万不要日常跑 —— 每日再平衡实测会把复利终值砍掉一大半（见 resize_on_drift 说明）。
    rebalance = True if "--rebalance" in argv else None

    cfg = M.load_config()
    b = cfg["binance"]
    st = cfg["strategy"]

    M.log("=" * 100)
    M.log(" BTC 策略 · 币安下单与仓位调整")
    M.log("=" * 100)

    # ---- 闸门检查 ----
    # ⚠ 严格解析：bool("false")==True 会把「想关闭下单」误判成开启 → 意外真下单
    enabled = M.strict_bool(b.get("enabled"), "binance.enabled", default=False)
    try:
        bnc = Binance(cfg, testnet_override)
    except Exception as e:
        # 交易对填错 / 配置非法 → 直接退出，绝不用错值去查账户和下单
        M.log("")
        M.log("  ✘ 初始化失败：%s" % e)
        M.log("")
        M.log("=" * 100)
        return 6
    if testnet_override and bnc.testnet:
        # 主网配置 + --testnet 时，让下游告警去重 key 与实际连接环境一致：
        # 否则测试网失败会占掉 live|kind|bar 的 6 小时名额，吞掉主网真实告警。
        # 只改内存副本，绝不落盘、不改交易所端点（端点已由 bnc 覆盖）。
        cfg = dict(cfg)
        cfg["binance"] = dict(cfg["binance"])
        cfg["binance"]["use_testnet"] = True

    M.log("")
    M.log("【前置检查】")
    M.log("  %s 配置 enabled = %s" % ("✔" if enabled else "✘", enabled))
    M.log("  %s API Key %s" % ("✔" if bnc.has_keys() else "✘",
                               "已配置" if bnc.has_keys() else "未配置"))
    M.log("  %s 命令行 --live %s" % ("✔" if live_flag else "✘",
                                     "已加" if live_flag else "未加"))
    M.log("  连接目标：%s" % bnc.endpoint_label())
    M.log("  杠杆：%g× %s · %s（下单量系数随敞口变化）"
          % (float(b["leverage"]), E.MARGIN_CN,
             "双腿均走合约" if E.LONG_ON_FUT else "多头现货 / 空头合约"))
    M.log("  波动率目标 %.1f%% · 敞口上限 %.2f×"
          % (float(st["vt"]) * 100, float(st["exposure_cap"])))
    if rebalance:
        M.log("  ⚠ --rebalance：本次会把持仓名义强制对齐到「今日权益 × 今日敞口」")
        M.log("     （一次性动作，改完 vt / 敞口上限后用它把旧仓位拉到新目标；不要日常跑）")

    # ---- 网络预检 ----
    # 只探时间接口：不需要 key、不需要权限。通不了就一定下不了单，
    # 早点说清楚，比让用户在「查余额」那一步看到裸超时好得多。
    if bnc.has_keys():
        M.log("  正在探测币安交易接口 ...")
        reachable, why = bnc.preflight()
        M.log("  %s %s" % ("✔" if reachable else "✘", why))
        if not reachable:
            M.log("")
            M.log("  提示：行情下载（data-api.binance.vision）和交易接口是两套域名，")
            M.log("        行情能更新不代表这里能下单。")
            M.log("")
            M.log("=" * 100)
            return 3

    if status_only:
        if not bnc.has_keys():
            M.log("")
            M.log("  ✘ 未配置 API Key，无法读取账户。")
            M.log("    请编辑 monitor_config.json 的 binance.api_key / api_secret。")
            return 1
        if not enabled:
            M.log("")
            M.log("  提示：enabled 仍是 false，但 --status 只读不写，可以正常查看。")

    # ---- 行情与信号 ----
    M.log("")
    M.log("【信号】")
    # 解析 --refresh：日志多处提示「可加 --refresh 重拉」，以前这里没解析，
    # 用户照做却仍用旧缓存。现在真正生效（强制重拉行情）。
    refresh = "--refresh" in argv
    # 本机时钟校准：closed_bars 用「本机现在」判断哪根已收盘，时钟快几个小时就会
    # 把还在走的那根当成已收盘、用半成品收盘价算信号并真下单。btc_monitor 入口
    # 已有同样的校准，手动跑 btc_trade.py --live 的入口不能缺。
    # _send_once 只在 _offset is None 时才 sync_time，这里复用已算好的偏移不额外打请求。
    clock_off = None
    try:
        # 第48轮修：强制本次真实对时，避免复用 preflight 阶段留下的 0 偏移
        bnc._offset = None
        clock_off = bnc.sync_time()
    except Exception as e:
        M.log("  （时钟校准跳过：%s）" % e)
    if clock_off is None:
        M.log("  ⚠ 无法与币安服务器对时，本机时钟可能不准 → 拒绝下单"
              "（避免把未收盘日线当成已收盘）")
        if live_flag:                       # 第49轮修：main 内变量名是 live_flag，不是 live
            M.log("=" * 100)
            return 9
        clock_off = 0
    if abs(clock_off) > 600000:
        M.log("  ⚠ 本机时钟偏差 %.1f 分钟，已按服务器时间修正（建议校准系统时间）"
              % (clock_off / 60000.0))
    raw = M.load_bars(st["symbol"], force=refresh,
                      max_age_h=float(st.get("cache_max_age_hours", 1)))
    bars = M.closed_bars(raw, now_ms=int(time.time() * 1000) + clock_off)
    if not bars:
        # 一根已收盘日线都没有（数据异常 / 首次运行没拉到）→ 绝不能靠猜下单
        M.log("")
        M.log("  ✘ 没有可用的「已收盘」日线（行情数据异常）→ 停止，不下单。")
        M.log("    可加 --refresh 重拉行情后再试。")
        M.log("")
        M.log("=" * 100)
        return 7
    # ⚠ 必须显式转 int：config_problems 在本函数后面才执行；若 primary_set 写成
    #   ["10","30"]（JSON 手滑带引号），旧写法直接解包会把 str 传进 ema() →
    #   len(vals) < "10" 抛 TypeError，连「配置不合法」提示都看不到（静默崩溃）。
    #   btc_monitor 主流程已修同类问题，这里手动下单入口之前漏了，必须同步修。
    try:
        fast, slow = int(st["primary_set"][0]), int(st["primary_set"][1])
    except (KeyError, IndexError, TypeError, ValueError) as _e:
        M.log("")
        M.log("  ✘ 配置 strategy.primary_set 非法（%r）：%s → 拒绝下单。"
              % (st.get("primary_set"), _e))
        M.log("    应为两个整数，例如 [10, 30]。")
        M.log("=" * 100)
        return 10
    # 缺省字段跟随回测 E.REGIME_MA（50），不能默认 0（=关闭过滤）——
    # 否则配置缺 regime_ma 时实盘无过滤、回测仍 SMA50 过滤，信号静默分叉。
    sig = M.regime_long(bars, E.sig_ema_cross(bars, fast, slow),
                        st.get("regime_ma", E.REGIME_MA))
    # 周期相位门控在 E.backtest_hybrid / 实盘目标内部按「新开仓方向」执行
    bar_date = M.fdate(bars[-1]["t"])
    price = bars[-1]["close"]
    # 价格必须是个正数：下面 target_notional / price 会除零，NaN/Inf 会算出垃圾数量。
    # btc_monitor 有同样的检查，直接跑本脚本时也必须挡住。
    if not (isinstance(price, (int, float)) and price > 0
            and price == price and price not in (float("inf"), float("-inf"))):
        M.log("")
        M.log("  ✘ 最新收盘价异常（%r）→ 拒绝下单。" % (price,))
        M.log("    行情数据可能损坏，可加 --refresh 重拉后再试。")
        M.log("")
        M.log("=" * 100)
        return 8
    target_dir, expo, dvol = target_of(cfg, bars, sig)
    sig_label = M.sig_text(target_dir)

    M.log("  最新已收盘：%s  收盘 %.2f USDT" % (bar_date, price))
    M.log("  均线 EMA %d/%d · 日波动 %.2f%% · 信号 %s · 目标敞口 %.2f×"
          % (fast, slow, dvol * 100, sig_label, expo))

    # ---- 下单前的两道硬闸（和 btc_monitor 一致，直接跑本脚本时也不能漏）----
    # 少了这两道，缓存损坏 / 拉到错价时会按错价算数量 → 可能开出巨单。
    # --status 只读不写，允许看，不拦。
    if not status_only:
        # 第 0 道闸：配置合法性。写错的参数不会崩，只会静默下错仓 —— 宁可拒绝下单。
        _cfg_bad = config_problems(cfg)
        if _cfg_bad:
            M.log("")
            M.log("  ✘ 配置不合法，拒绝下单（怕下错仓）：")
            for x in _cfg_bad:
                M.log("     · " + x)
            M.log("    请修正 monitor_config.json 后重跑。")
            M.log("")
            M.log("=" * 100)
            return 9
        _ref30 = sum(b["close"] for b in bars[-30:]) / float(min(30, len(bars)))
        if _ref30 > 0 and (price / _ref30 > 5.0 or price / _ref30 < 0.2):
            M.log("")
            M.log("  ✘ 价格异常：最新收盘 %.2f 与近 30 日均价 %.2f 相差 %.1f 倍，"
                  "疑似数据错位 → 拒绝下单。" % (price, _ref30, price / _ref30))
            M.log("    请先确认行情数据正常（可加 --refresh 重拉），再重跑。")
            M.log("")
            M.log("=" * 100)
            return 4
        _lag = (time.time() * 1000.0 + clock_off - bars[-1]["t"]) / 86400000.0
        if _lag > M.STALE_BAR_DAYS:
            M.log("")
            M.log("  ✘ 行情不是最新的：最新已收盘日线是 %s，距今 %.1f 天（阈值 %.1f）→ 拒绝下单。"
                  % (bar_date, _lag, M.STALE_BAR_DAYS))
            M.log("    多半是网络拉取一直失败、只能读本地旧缓存。可加 --refresh 重拉后再试。")
            M.log("")
            M.log("=" * 100)
            return 5

    # ---- 只读模式 ----
    if status_only:
        show_status(cfg, bnc, bar_date, sig_label, target_dir, expo, price)
        M.log("")
        M.log("=" * 100)
        return 0

    # ---- 演练 ----
    if not (enabled and live_flag):
        M.log("")
        M.log("【演练模式】不会真实下单")
        if not enabled:
            M.log("  原因：monitor_config.json 的 binance.enabled 还是 false。")
            M.log("  要开启：把 enabled 改成 true、填好 api_key/api_secret，")
            M.log("          再双击「一键下单.bat」（等价于 --live）。")
        elif not live_flag:
            M.log("  原因：命令行没加 --live。")
        if not bnc.has_keys():
            M.log("")
            M.log("  ⚠ 没有 API Key，无法读取真实账户，只能给目标方向：")
            _base_est = float(st.get("base_capital_usdt", 1000.0))
            M.log("    目标：%s · 权益 %.2f USDT × 敞口 %.2f× = 名义 %.2f USDT"
                  % (sig_label, _base_est, expo, _base_est * expo))
            M.log("    （按本金 %.0f USDT 估算，实际以账户余额为准）" % _base_est)
            M.log("")
            M.log("=" * 100)
            return 0
        # 有 key 但未开启 → 读账户做演练对账
        ok, rounds, snap = execute(cfg, bnc, target_dir, expo, price,
                                   bar_date, sig_label, live=False, resize=rebalance)
        M.log("")
        M.log("=" * 100)
        return 0

    # ---- 真实下单 ----
    got, owner = claim_lock()
    if not got:
        M.log("")
        M.log("  ✘ 另一个下单进程正在运行（%s），本次退出。" % owner)
        M.log("    等它结束，或确认没有进程在跑后删掉：%s" % LOCK_PATH)
        M.log("")
        M.log("=" * 100)
        return 2

    try:
        M.log("")
        M.log("【真实下单】")
        ok, rounds, snap = execute(cfg, bnc, target_dir, expo, price,
                                   bar_date, sig_label, live=True, force=force,
                                   lock=False, resize=rebalance)   # 本函数已持有锁
        M.log("")
        if snap is None:
            # 第 1 轮 snapshot 就失败（读不到账户）→ execute 已告警并返回失败
            M.log("【执行后账户】读账户失败，未能获取执行后快照（详见上方日志）")
            M.log("=" * 100)
            return 1
        M.log("【执行后账户】")
        M.log("  现货 %.8f %s（%.2f USDT）· USDT 可用 %.2f"
              % (snap["spot_qty"], bnc.base, snap["spot_val"], snap["usdt_free"]))
        M.log("  合约 %+.3f · 浮盈 %+.2f · 权益 %.2f USDT"
              % (snap["fut_amt"], snap["fut_upnl"], snap["equity"]))
        M.log("")
        M.log("  成交记录已追加到 %s" % TRADE_LOG)
        M.log("  快照已写入 %s" % TRADE_STATE)
        M.log("")
        M.log("=" * 100)
        return 0 if ok else 1
    finally:
        release_lock()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        err = traceback.format_exc()
        _msg = str(e)
        # 限流封禁不是「代码出错」，不该甩一整页 traceback 让人以为程序坏了。
        if "HTTP 418" in _msg or "-1003" in _msg:
            M.log("")
            M.log("✘ 被币安限流封禁，本次没有执行任何下单动作。")
            M.log(_msg)
            M.log("  等解封后重跑即可；这期间别反复重试（会延长封禁）。")
            sys.exit(6)
        M.log("运行出错：")
        M.log(err)
        try:
            with open(os.path.join(HERE, "trade_log.txt"), "a", encoding="utf-8") as f:
                f.write("\n[ERROR] %s\n%s\n" % (M.fdt(), err))
        except Exception:
            pass
        sys.exit(1)
    finally:
        # 无论正常结束、异常、还是 sys.exit，都把本次运行过程落到 trade_run.log
        dump_run_log()
