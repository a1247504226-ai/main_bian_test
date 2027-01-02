# -*- coding: utf-8 -*-
# BTC_STRATEGY_MARK_V2 —— 统一拉取脚本的回退保护标记，勿删勿改（改了会被误判为旧版跳过更新）
"""
BTC 日线趋势策略 · 每日检测（邮件推送 + 可选币安下单）
============================================================

只跟踪**一套**策略（没有备选方案，也没有第二套参数）：

    双均线 EMA 10/30 + SMA50 只约束多头 + 波动率目标仓位
    载体：多头走现货（不付资金费，敞口 ≤1）或合约（敞口可 >1，付资金费、有爆仓线）；
          空头走合约 1× 逐仓。由 monitor_config.json 的 strategy.long_leg 决定。

趋势过滤规则（strategy.regime_ma，默认 50，设 0 关闭）：
    收盘价 > SMA(50) 才允许做多；收盘价在均线下方时把做多信号置 0，**空头照做**。
    只约束多头是因为 BTC 的暴跌段几乎都在长期均线下方，
    挡掉「均线下方抄底做多」能明显削回撤（2022 年 -33.0% → -19.6%），
    而空头本来就是靠下跌赚钱，不该被均线挡住（双向过滤反而更差）。

空头腿杠杆（binance.leverage，默认 1）：
    名义仓位 = 权益 × 敞口，与杠杆无关 → 杠杆只决定保证金占用与爆仓线，不影响收益。
    1× 逐仓：保证金占权益 100%，价格反弹 +100% 才爆仓（基本等于不爆）；
    2× 逐仓：保证金占权益 50%，价格反弹 +50% 就爆仓。
    历史空头最深逆行 +22.89%，1× 安全余量 77.11pp，2× 只剩 27.11pp。
    注：1× 逐仓会占满 100% 保证金，所以实盘下单会自动留 1% 缓冲（见 build_order_plan）。

每天在日线收盘后跑一次，输出：最新已收盘 K 线、当前信号与目标持仓、
**持仓成本价 / 现价 / 浮动盈亏**、是否需要动作、空头腿距爆仓线的安全边际，
并把结果以「手机可直接阅读的表格邮件」推给你。

邮件有两种形态：
    · 仓位有变化 → 顶部红色横幅「仓位变更提醒」，逐条列出要做的动作
    · 仓位没变化 → 顶部绿色提示「仓位不变」，正常汇报当前持仓与盈亏

用法
----
    python btc_monitor.py                 检测 + 按配置发邮件
    python btc_monitor.py --no-mail       只检测，不发邮件
    python btc_monitor.py --refresh       强制重新拉取最新行情
    python btc_monitor.py --live          允许真实下单（还需配置 enabled=true）
    python btc_monitor.py --json out.json 额外把结果写成 JSON
    python btc_monitor.py --dump-html p.html  把邮件正文另存为 HTML（本地预览用，不发邮件）
    python btc_monitor.py --reset-state   清空本地状态（重新建立基准）
    python btc_monitor.py --force-mail    同一根日线已发过邮件时，仍然再发一封
    python btc_monitor.py --no-trade       显式禁止下单（--json/--dump-html/--no-mail 同样只读，不会下单）

口径说明
--------
· 邮件/日志的主口径是【从现在起算 + 滚仓】：本金就是 base_capital_usdt（默认 1000 U），
  从你实际开始跟单那一笔起计入账户，之后每笔名义 = 当时账户权益 × 敞口，
  赚的滚进下一笔、亏的缩小下一笔。账户现值 = 本金 + 已实现（参与后平掉的）+ 当前浮盈。
  参与之前的历史回测盈亏**不计入**（那是回测数据，不是实盘）。
· 同时给一行【回测全程参考】：若从数据起点（2017-08）就用 base 一路跟着做，
  固定本金（每笔按 base 开仓）终值约 9,900 U（约 10 倍），
  滚仓（每笔按当时权益开仓、利润滚入下一笔）终值约 162,000 U（约 162 倍）。
  这两个数字每多一根已收盘日线都会小幅变动，**以邮件正文打印的为准**，别拿这里当常数。
· 两者收益率完全相同，滚仓只是把绝对金额放大约 16 倍。不要混用。

安全设计
--------
· 下单默认「关闭 + 演练」：monitor_config.json 里 binance.enabled 默认 false，
  且必须命令行显式加 --live 才可能真实发单。任何一步不满足，都只打印计划不下单。
· 密钥缺失、网络失败、余额不足 → 一律降级为「只报告不下单」，绝不盲目下单。
· 持仓成本价按回测口径（信号翻转次日开盘成交）从历史推演，不依赖任何外部接口。
· 同一根已收盘日线**只发一封邮件**：state 里记 last_mailed_bar，重复运行自动跳过。
  这样即便计划任务 / 手动双击 / 批处理重试叠加触发，你也不会收到多封重复邮件
  （确实想强发时用 --force-mail）。
"""

import hashlib
import hmac
import json
import math
import os
import smtplib
import ssl
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import btc_strategy as E                      # 单一事实来源：数据 / 信号 / 引擎 / 统计

CONFIG_PATH = os.path.join(HERE, "monitor_config.json")
STATE_PATH = os.path.join(HERE, "monitor_state.json")
LOG_PATH = os.path.join(HERE, "monitor_log.txt")

# 发信锁超过这个时长还挂着 → 认定为上次异常退出留下的僵尸锁，接管重发
MAIL_LOCK_STALE_SEC = 600

# 最新已收盘日线距今超过这么多天 → 数据不新鲜（拉取一直失败在读旧缓存），禁止真实下单
STALE_BAR_DAYS = 3.0

DEFAULT_CFG = {
    "email": {
        "enabled": True,
        "sender": "", "password": "", "to": [],
        "server": "smtp.163.com", "port": 465, "use_ssl": True,
        "max_retries": 3,
        "strategy_label": "BTC动量策略 · SMA50过滤 双腿合约 3×杠杆全仓（仓位浮动）",
        # 邮件标题的短标签：标题刻意做短，避免 QQ 邮箱等客户端截断关键信息。
        # 想改标题前缀就改这里（如 "BTC策略"）；完整策略名仍由 strategy_label 显示在正文。
        "subject_tag": "BTC",
    },
    "binance": {
        "enabled": False, "use_testnet": True,
        "api_key": "", "api_secret": "",
        "spot_base": "https://api.binance.com",
        "futures_base": "https://fapi.binance.com",
        "testnet_spot_base": "https://testnet.binance.vision",
        "testnet_futures_base": "https://testnet.binancefuture.com",
        # ⚠ 这些默认值必须与当前交付策略口径一致（3× 全仓双腿合约），
        #   否则误删配置文件后全新安装会生成另一套策略：邮件按全仓2×写、
        #   实际演练却按逐仓1×跑，用户完全看不出口径变了。
        "symbol": "BTCUSDT", "leverage": 3, "margin_type": "CROSSED",
        "auto_live": False, "auto_stop_order": True,
        "stop_working_type": "MARK_PRICE",
        "min_notional_usdt": 20.0,
        # 持仓期间要不要按当日波动率调仓。默认 False = 只在进场那天定名义，
        # 之后整段持有不动（= 回测口径）。开成 True 等于给策略加「每日再平衡」，
        # 实测 9 年终值 162.62× → 55.97×，不要开。
        "resize_on_drift": False,
        # 代理：留空 = 直连（和行情下载一致）。需要科学上网才能连币安的机器上
        # 填 http://127.0.0.1:7890 这类本地代理地址。
        "proxy": "",
    },
    "strategy": {
        "symbol": "BTCUSDT", "vt": 0.07, "exposure_cap": 3.0, "atr_n": 7,
        # 减半后 17–30 月禁多（只禁多不反手，空头照做）；0/0 关闭
        "halving_long_blackout_start": 17, "halving_long_blackout_end": 30,
        # 熊底不做空（第52轮）：减半后 30 月起且距峰回撤 ≥65% 认定熊底 →
        # 空头信号清 0 并锁到下一轮顶部窗口（下一减半+17月）。与回测引擎同口径。
        "bear_bottom_start_month": 30, "bear_bottom_dd": 0.65,
        # 多头载体：btc_strategy 读的是 strategy.long_leg（以前默认值错放在
        # binance 段里 → 配置缺字段时改了也没人认）。
        "long_leg": "fut",
        "regime_ma": 50,          # 只约束多头：收盘价 > SMA(regime_ma) 才允许做多；0 = 关闭
        "warmup": 60, "cache_max_age_hours": 1,
        # 4 年减半周期·加U日历（第51轮）：邮件常驻「周期窗口」卡片 + 切窗当天橙色提醒。
        # 窗口划分来自历史 3 个完整周期的统计（底 ≈ 减半前 17 月、顶 ≈ 减半后 11–18 月），
        # 只做资金安排提醒，不影响任何交易信号。false 可关。
        "cycle_calendar": True,
        "base_capital_usdt": 1000.0,
        "primary_set": [10, 30],  # 唯一的参数组：双均线 EMA 10/30
        # 空头逆行 5% 市价止损（成本价 × 1.05 买回）。填 0 关闭。
        # 必须和交付口径一致：少了它，全新安装会静默跑「无止损」的另一套策略。
        "short_stop": 0.05,
        "long_stop": 0.20,
        # True = 当前这笔不计入账户（用户没参与），等下一次仓位变化再按本金开始计算
        "participate_from_next_trade": False,
        "always_mail": True, "mail_only_on_change": False,
    },
}

# 邮件配色（涨红跌绿，A 股/国内习惯）
C_UP = "#c0392b"      # 红 = 盈利
C_DOWN = "#1e8449"    # 绿 = 亏损
C_MUTED = "#66788a"

MARGIN_BUFFER = 0.01  # 保证金缓冲：满仓时保证金会占满 100%，留 1% 否则交易所拒单
MMR = 0.005           # BTCUSDT U本位全仓基础维持保证金率 0.5%（小资金档）


def short_size_factor(lev, expo=1.0):
    """
    下单量系数：把名义压到「保证金 + 手续费一定开得出来」的范围内。

    名义 = 权益 × expo，保证金 = 名义 / lev = 权益 × expo / lev。
    要求保证金 ≤ 权益 × (1 - MARGIN_BUFFER)  →  expo/lev ≤ 1-buffer
    所以系数 = min(1, lev × (1-buffer) / expo)。

    几个关键点：
      · lev=1, expo=1 → 0.99（1× 满仓会占满 100% 保证金，必须留 1%）
      · lev=2, expo=2 → 0.99（2 倍仓位下保证金同样占满，仍需留 1%）
      · lev=2, expo=1 → 1.0 （保证金只占 50%，不用缩）
    """
    l = float(lev)
    e = float(expo) if expo else 0.0
    if e > 0:
        return min(1.0, l * (1.0 - MARGIN_BUFFER) / e)
    return min(1.0, l * (1.0 - MARGIN_BUFFER))


def crossed_liq_pct(cfg, expo=None):
    """CROSSED 全仓强平逆行 ≈ (权益 − 维持保证金) / 名义 = 1/名义倍数 − MMR。

    与逐仓（保证金/名义 = 1/杠杆）不同：全仓下未占用的权益缓冲也能一起扛亏，
    所以强平线由【名义倍数】决定，不由杠杆决定。lev=3/cap=3.0 时实盘名义 2.97×，
    全仓强平 ≈ 1/2.97 − 0.5% = 33.2%，逐仓保守线是 1/3 = 33.3%（基本一致）。
    """
    try:
        lev = max(float(cfg["binance"].get("leverage") or 1.0), 1.0)
        cap = float((cfg.get("strategy") or {}).get("exposure_cap") or 1.0)
    except (TypeError, ValueError):
        lev, cap = 1.0, 1.0
    e = float(expo) if expo else cap
    nom = min(e, lev * (1.0 - MARGIN_BUFFER))
    if nom <= 0:
        return 1.0 / lev
    return (1.0 - nom * MMR) / nom


def is_crossed(cfg):
    return str(((cfg or {}).get("binance") or {}).get("margin_type") or "CROSSED").upper() == "CROSSED"


def liq_dual_txt(cfg, expo=None, direction=""):
    """全仓实际强平线说明；逐仓 ISOLATED 模式返回空串，避免同句混用两套口径。"""
    if not is_crossed(cfg):
        return ""
    _dir_part = (direction + " ") if direction else ""
    return ("CROSSED 全仓实际约 %s%.1f%%（全仓由名义倍数决定，未占用余额也能扛亏）"
            % (_dir_part, crossed_liq_pct(cfg, expo) * 100))


# ==============================================================================
# 0. 工具
# ==============================================================================
def strict_bool(v, name="开关", default=False):
    """
    严格解析配置里的布尔开关。

    ⚠ 绝不能直接用 bool(v)：bool("false") == True（非空字符串为真）！
      用户把 enabled 从 true 改成带引号的 "false" 想关闭下单，
      bool("false") 却当成开启 → 意外真实下单，直接违背「宁愿不下单」。
    只认：真正的 bool；大小写不敏感的 "true"/"false"（可带空格）；
    以及 1/0 数字。其它一律返回 default 并记录警告。
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "yes", "1", "on"):
            return True
        if s in ("false", "no", "0", "off", ""):
            return False
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if v == 1:
            return True
        if v == 0:
            return False
    log("  ⚠ 配置 %s = %r 不是合法布尔值 → 按 %s 处理（请改成 true/false 不带引号）"
        % (name, v, default))
    return default


def _unknown_args(argv, known, value_flags=()):
    """
    返回 argv 里无法识别的参数。

    为什么必须校验：参数是按 `"--xxx" in argv` 精确匹配的，拼错/带等号
    （--testnet=1、--no-trad）会被静默忽略 → 用户以为在测试网或以为禁止下单，
    实际连主网真下单。宁可报错退出，也不能猜。
    value_flags 是「后面跟一个取值」的参数（如 --json <路径>），其取值不算未知。
    """
    # 第48轮修：value_flags 的取值若以 -- 开头，说明是漏填参数（如 `--dump-html --no-mail`），
    # 旧写法会无条件吞掉后一参数 → --no-mail 失效、生成名为 --no-mail 的文件并照常发信。
    bad, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a in value_flags:
            if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
                bad.append("%s 缺少参数值" % a)
            i += 2
            continue
        if a in known:
            i += 1
            continue
        bad.append(a)
    return bad


def deep_merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if k.startswith("_"):
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    if not os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CFG, f, ensure_ascii=False, indent=2)
        return DEFAULT_CFG
    # utf-8-sig：记事本「UTF-8 带 BOM」保存的配置/状态也能读，普通 UTF-8 不受影响。
    # 用 utf-8 读带 BOM 的 JSON 会抛 "Unexpected UTF-8 BOM"，monitor 直接退出 2。
    with open(CONFIG_PATH, encoding="utf-8-sig") as f:
        user = json.load(f)
    return deep_merge(DEFAULT_CFG, user)


def load_state():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8-sig") as f:
                st = json.load(f)
            if not isinstance(st, dict):
                # 顶层不是对象（被人手改成数组/字符串/数字）→ 后面 state.get 会
                # AttributeError 裸崩。按损坏处理，至少能说清楚。
                raise ValueError("顶层不是 JSON 对象（是 %s）" % type(st).__name__)
            return st
        except Exception as e:
            # 不能静默重置：这里面存着「是否已开始参与」「这根日线发过信没有」。
            # 悄悄重来会让账户退回「尚未参与」，用户会以为程序算错了。
            log("  ⚠ monitor_state.json 读不出来（%s），已按首次运行处理" % e)
            log("    上一份内容已备份为 monitor_state.broken.json，需要的话手工核对。")
            try:
                os.replace(STATE_PATH, os.path.join(HERE, "monitor_state.broken.json"))
            except Exception:
                pass
    return {"version": 1, "positions": {}, "last_run": None, "last_bar": None,
            "last_mailed_bar": None, "last_mail_at": None, "alerts": []}


def save_state(st):
    """原子写：先写临时文件再 os.replace。

    直接覆盖的话，写到一半断电/强杀会留下半个 JSON，下次读到解析失败 →
    状态被静默重置（participating 丢失 = 账户退回「尚未参与」）。
    """
    tmp = "%s.%d.tmp" % (STATE_PATH, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass
    os.replace(tmp, STATE_PATH)


def _flush_log():
    """把本次 LOG_BUF 追加落盘。早退路径也要调，否则只剩半截日志/没有日志。"""
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("\n" + "=" * 100 + "\n")
            f.write("运行时间：%s\n" % fdt())
            f.write("\n".join(LOG_BUF) + "\n")
    except Exception:
        pass


LOG_BUF = []


# ---- 跨平台输出编码 ----
# Linux cron 的 LANG 常常是 C / POSIX（ASCII），中文日志会直接抛 UnicodeEncodeError
# 把整个脚本打断。这里在入口处强制 UTF-8，比在每个 print 里兜底可靠得多。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def log(msg=""):
    s = str(msg)
    LOG_BUF.append(s)
    try:
        # flush=True：cron 把输出重定向到文件时是块缓冲，进程被 kill 会丢日志
        print(s, flush=True)
    except UnicodeEncodeError:
        # 极端情况下终端仍不接受中文 → 转成 ASCII 转义，至少不让脚本崩
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        try:
            print(s.encode(enc, "replace").decode(enc, "replace"), flush=True)
        except Exception:
            pass


def fdate(ms):
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


def fdt(ms=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ms / 1000 if ms else None))


def pct(v, d=1):
    return ("%+." + str(d) + "f%%") % (v * 100)


def mult(v):
    return "%.2f×" % v


def money(v, d=2):
    """带千分位与正负号：+1,234.56 / -98.70"""
    return format(v, "+,." + str(d) + "f")


def sig_text(v):
    return {1: "做多", -1: "做空", 0: "空仓"}.get(v, "空仓")


def sig_color(v):
    return C_UP if v > 0 else (C_DOWN if v < 0 else C_MUTED)


def regime_long(bars, sig, ma):
    """
    只约束多头的趋势过滤：收盘价在 SMA(ma) 下方时把做多信号置 0，做空信号原样保留。
    ma 为 0 / None / <=1 时不过滤（原样返回）。

    只约束多头的原因：BTC 的暴跌段几乎都发生在长期均线下方，
    挡掉「均线下方抄底做多」能明显削回撤（2022 年 -33.0% → -19.6%）；
    而空头本来就靠下跌赚钱，不该被均线挡住 —— 实测「只约束空头」或「双向过滤」都更差。
    """
    # ⚠ 与回测 E.regime_long 严格对齐：None 视为「用默认 SMA」而不是「关闭过滤」。
    #   否则配置写成 "regime_ma": null 时，实盘会静默变成无过滤（多开均线下方的多头），
    #   而回测仍按 SMA50 过滤 —— 实盘信号与回测分叉，回撤改善全部失效。
    if ma is None:
        ma = E.REGIME_MA
    if not ma or int(ma) <= 1:
        return list(sig)
    c = [b["close"] for b in bars]
    m = E.sma(c, int(ma))
    out = list(sig)
    for i in range(len(bars)):
        # 与 E.regime_long 完全一致：只约束多头，NaN 区不能把空头一起清零（#100 的实盘侧漏修）
        if sig[i] <= 0:
            continue
        if m[i] != m[i] or c[i] <= m[i]:    # NaN 自检 + 多头在均线下方 → 置 0
            out[i] = 0
    return out


# ==============================================================================
# 1. 数据：只取「已收盘」的日线
# ==============================================================================
def closed_bars(bars, now_ms=None):
    """
    丢掉最后一根尚未收盘的 K 线。
    币安日线以 UTC 00:00 为起点，收盘时间 = open_time + 1 天。
    这样信号只建立在真正收盘的 K 线上，避免用未走完的当日行情做决策。
    """
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    return [b for b in bars if b["t"] + E.DAY_MS <= now_ms]


def load_bars(symbol, force=False, max_age_h=1.0):
    """
    取行情。缓存超过 max_age_h 小时就重新拉，避免每日任务读到旧数据。
    网络失败时回退到本地缓存（有总比没有好），但会明确提示。

    注意这里用的是 E.cache_is_stale()，除了「太旧」，它还会挡住一种更隐蔽的坏数据：
    最后一根日线在它收盘之前就被写进了缓存，那根的 close 是半成品。
    定时任务是 08:01 本地 = 00:01 UTC，正好在 UTC 换日后 1 分钟 ——
    如果上一次是前一天 23:30 UTC 左右手动跑的，缓存只有半小时，
    按「小时数」判断算新鲜，但里面那根的收盘价其实是 23:30 的价格。
    """
    path = os.path.join(E.DATA_DIR, "%s_1d.csv" % symbol)
    age = None
    if os.path.exists(path):
        age = (time.time() - os.path.getmtime(path)) / 3600.0
    if not force and os.path.exists(path):
        stale, why = E.cache_is_stale(symbol, max_age_days=max_age_h / 24.0)
        if not stale:
            log("      使用本地缓存（%.2f 小时前更新，阈值 %.1f 小时）" % (age, max_age_h))
            return E.load(symbol)
        log("      本地缓存需要更新：%s" % why)
    # 网络拉取：失败、或「最新已收盘日线还没出来」都重试。
    # ⚠ 只在发邮件之前重试，绝不重跑整个脚本（bat 层重跑会导致重复发信）。
    # 为什么要等新日线：08:01 本地 = 00:01 UTC，紧贴日线收盘（00:00 UTC）仅 1 分钟，
    # 币安偶尔还没把这根结算完，这时拉到的是「昨天那根」—— 信号会错一天。
    now_ms = int(time.time() * 1000)
    expect_t = (now_ms // E.DAY_MS) * E.DAY_MS - E.DAY_MS   # 最新已收盘日线应有的开盘时间
    last_err = None
    got = None
    for attempt in range(1, 7):
        try:
            got = E.ensure_data(symbol, refresh=True)
        except Exception as e:
            got, last_err = None, "%s: %s" % (type(e).__name__, e)
        if got:
            closed = [b for b in got if b["t"] + E.DAY_MS <= now_ms]
            if closed and closed[-1]["t"] >= expect_t:
                return got                      # 新日线已到，正常返回
            last_err = ("最新已收盘日线仍是 %s（应为 %s）"
                        % (E.fdate(closed[-1]["t"]) if closed else "无", E.fdate(expect_t)))
        if attempt < 6:
            wait = min(10.0 * attempt, 30.0)
            log("      行情未就绪（%s），%.0f 秒后重试（第 %d/6 次）..." % (last_err, wait, attempt))
            time.sleep(wait)
    if got:
        log("      ⚠ 新日线仍未就绪，继续用已拿到的数据（截止 %s）" % E.fdate(got[-1]["t"]))
        return got
    if os.path.exists(path):
        log("      ⚠ 拉取失败（%s），回退到 %.2f 小时前的本地缓存 —— 数据可能不是最新"
            % (last_err, age or -1))
        return E.load(symbol)
    raise RuntimeError("行情数据拿不到：%s" % last_err)


# ==============================================================================
# 2. 方案检测
# ==============================================================================
def exposure_at(bars, cfg, i):
    """第 i 根 K 线执行时的敞口倍数 = min(上限, 波动率目标 / 前一日波动率)。"""
    st = cfg["strategy"]
    a = E.atr(bars, st["atr_n"])
    j = max(i - 1, 0)
    dvol = a[j] / bars[j]["close"] if a[j] == a[j] else 0.05    # NaN 自检
    return (min(st["exposure_cap"], st["vt"] / dvol) if dvol > 0 else st["exposure_cap"]), dvol


def derive_position(bars, sig, cfg, tag, pending=False, next_bar=None, since=None):
    """
    从信号历史推演出「当前这一笔持仓」的明细，同时给两套口径：

    【滚仓口径 · 主口径】since = 你实际开始跟单那一笔的入场日（state 里的 participate_from）。
        从那笔起账户从 base_capital_usdt（默认 1000 U）起步，
        每笔名义 = 当时账户权益 × 敞口 → 赚了自动放大下一笔，亏了自动缩小。
        数学上等价于：我的盈亏 = 引擎盈亏 × (我的权益 / 引擎当时的权益)。
        since 为空（还没参与）时退化为 base，即「固定本金」，与旧行为一致。

    【固定本金口径 · 对照】每笔都按固定的 base_capital_usdt 重新起算，不复利。
        pnl_fixed = pnl_engine × base / equity[entry_i - 1]
        （敞口倍数在分子分母同时出现，自动约掉，缩放是精确的。）
        只用来给「参与之前」的历史交易作参考。

    两套口径的交易规则完全相同，唯一区别是「赚到的钱要不要立刻滚进下一笔」。

    口径与回测一致：信号在第 i 根收盘确认 → 第 i+1 根开盘成交（含滑点）。
    因此成本价 = 翻转次根的开盘价，而不是今天的收盘价。
    """
    st = cfg["strategy"]
    base = float(st.get("base_capital_usdt", 1000.0))
    lev = float(cfg["binance"]["leverage"])
    sig = regime_long(bars, sig, st.get("regime_ma", E.REGIME_MA))   # 幂等：调用方已过滤也无妨
    sig = E.halving_blackout(bars, sig)                              # 减半周期禁多，与回测同口径
    sig = E.bear_bottom_short_block(bars, sig)                       # 熊底禁空，与回测同口径
    res = E.backtest_hybrid(bars, sig, E.CAPITAL, L=lev,
                            exposure_cap=st["exposure_cap"], vt=st["vt"],
                            atr_n=st["atr_n"], warmup=st["warmup"],
                            long_on_fut=E.LONG_ON_FUT)
    eq = res["equity"]
    n = len(bars)
    cur_sig = sig[-1]
    cur_px = bars[-1]["close"]
    comp_scale = (base / E.CAPITAL) if E.CAPITAL else 1.0

    # ---- 参与起点之后的滚仓链（必须先算：recent 明细与当前持仓都要用）----
    # since = 你真正开始跟单那一笔的入场日（落盘在 monitor_state.json 的 participate_from）。
    # 从那笔起账户就是 base（默认 1000 U），之后每笔名义 = 当时账户权益 × 敞口，
    # 赚的自动滚进下一笔、亏的自动缩小下一笔 —— 这就是滚仓（复利）。
    # 数学上等价于：我的盈亏 = 引擎盈亏 × (我的权益 / 引擎当时的权益)。
    # 参与之前的历史交易不属于你，只按「每笔 base 固定本金」折算作参考。
    acc = base                 # 参与后的账户权益（滚仓口径，逐笔滚）
    realized_since = 0.0       # 参与后已平仓的累计盈亏（滚仓口径）
    part_n = 0                 # 参与后已平仓的笔数
    chain = []                 # 与 res["trades"] 一一对应
    for t in res["trades"]:
        j = t["entry_i"] - 1
        e_ref = eq[j] if (0 <= j < n and eq[j]) else E.CAPITAL
        _d = fdate(bars[t["entry_i"]]["t"])
        # 引擎的逐笔 pnl 里没扣合约「开仓」手续费（现货的扣了），
        # 这里补上，否则滚仓链会系统性高估（9 年 138 笔累计约 1.8%）。
        _p = t["pnl"]
        if t.get("leg") == "fut":
            try:
                _ex, _ = exposure_at(bars, cfg, t["entry_i"])
                _p -= e_ref * _ex * E.FUT_FEE
            except Exception:
                pass
        if since and _d >= since:
            my = _p * (acc / e_ref) if e_ref else 0.0
            acc += my
            realized_since += my
            part_n += 1
        else:
            my = None
        chain.append({"my_pnl": my, "e_ref": e_ref, "date": _d, "p": _p})

    # ---- 历史已平仓交易 ----
    realized, closed_n, wins = 0.0, 0, 0
    gross_win, gross_loss = 0.0, 0.0
    recent = []
    for k, t in enumerate(res["trades"]):
        e_ref = chain[k]["e_ref"]
        scale = base / e_ref if e_ref else 0.0
        pnl = chain[k]["p"] * scale
        realized += pnl
        closed_n += 1
        if chain[k]["p"] > 0:               # 胜率/盈亏比用引擎原始金额，避免被复利缩放放大
            wins += 1
            gross_win += chain[k]["p"]
        else:
            gross_loss += -chain[k]["p"]
        recent.append({
            "entry_date": fdate(bars[t["entry_i"]]["t"]),
            "exit_date": fdate(bars[t["exit_i"]]["t"]),
            "dir": t["dir"], "entry_px": t["entry_px"], "exit_px": t["exit_px"],
            "pnl": pnl, "comp_pnl": t["pnl"] * comp_scale,
            "my_pnl": chain[k]["my_pnl"],
            "liq": bool(t.get("liq")), "leg": t.get("leg"),
            "why": t.get("why"),
            "idx": k,                    # 在 res["trades"] 里的位置
        })
    win_rate = (wins / closed_n) if closed_n else 0.0
    losses = closed_n - wins
    pl_ratio = ((gross_win / wins) / (gross_loss / losses)) if (wins and losses and gross_loss) else 0.0

    # ---- 刚平仓的那一笔：信号在「最后一根」才翻成空仓 ----
    # 引擎的规则是「第 i 根收盘确认 → 第 i+1 根开盘成交」。最后一根翻 0 时，
    # 平仓要等下一根开盘，可这根还不存在 —— 于是这笔在引擎里仍算持仓（不进 trades），
    # 而 cur_sig=0 又让它进不了「当前持仓」。两边都不显示 = 邮件里凭空消失。
    # 补一根虚拟 K 线（open=close=今日开盘价）让引擎自然平掉它，只用于展示，不动主结果。
    just_closed = None
    if cur_sig == 0 and n >= 2 and sig[-2] != 0:
        px = (next_bar or {}).get("open") or cur_px
        if px and px > 0:
            vb = list(bars) + [{"t": bars[-1]["t"] + E.DAY_MS, "open": px, "high": px,
                                "low": px, "close": px, "v": 0.0}]
            vs = list(sig) + [0]
            try:
                r2 = E.backtest_hybrid(vb, vs, E.CAPITAL, L=lev,
                                       exposure_cap=st["exposure_cap"], vt=st["vt"],
                                       atr_n=st["atr_n"], warmup=st["warmup"],
                                       long_on_fut=E.LONG_ON_FUT)
                if len(r2["trades"]) > len(res["trades"]):      # 确实新增了一笔才用
                    t = r2["trades"][-1]
                    j2 = t["entry_i"] - 1
                    e2 = r2["equity"]
                    e_ref2 = e2[j2] if (0 <= j2 < len(e2) and e2[j2]) else E.CAPITAL
                    s2 = base / e_ref2 if e_ref2 else 0.0
                    # 同主链：补上合约开仓手续费（引擎逐笔 pnl 里没扣）
                    _p2 = t["pnl"]
                    if t.get("leg") == "fut":
                        try:
                            _ex2, _ = exposure_at(bars, cfg, t["entry_i"])
                            _p2 -= e_ref2 * _ex2 * E.FUT_FEE
                        except Exception:
                            pass
                    # 这笔如果在你参与之后开仓，也要滚进账户（它是最后一笔，直接接在链尾）
                    _d2 = fdate(bars[t["entry_i"]]["t"])
                    if since and _d2 >= since:
                        my2 = _p2 * (acc / e_ref2) if e_ref2 else 0.0
                        acc += my2
                        realized_since += my2
                        part_n += 1
                    else:
                        my2 = None
                    just_closed = {
                        "entry_date": _d2,
                        "exit_date": fdate(vb[t["exit_i"]]["t"]),
                        "dir": t["dir"], "entry_px": t["entry_px"], "exit_px": t["exit_px"],
                        "pnl": _p2 * s2, "comp_pnl": _p2 * comp_scale,
                        "my_pnl": my2,
                        "engine_pnl": _p2, "e_ref": e_ref2,
                        "liq": bool(t.get("liq")), "leg": t.get("leg"),
                        "why": t.get("why"),
                        "just_closed": True,
                    }
                    recent.append(just_closed)
                    # ⚠ 这笔刚平仓也要计入「已实现 / 笔数 / 胜率 / 盈亏比」：
                    #   以前只 append 到 recent（和滚仓链），固定本金口径的 realized、
                    #   closed_n、wins 全漏掉它 → 邮件笔数/胜率/盈亏比漏最后一笔，
                    #   账户现值也少这一笔（浮盈归零了却不进已实现，钱凭空消失）。
                    _pnl_fixed = _p2 * s2
                    realized += _pnl_fixed
                    closed_n += 1
                    if _p2 > 0:
                        wins += 1
                        gross_win += _p2
                    else:
                        gross_loss += -_p2
                    win_rate = (wins / closed_n) if closed_n else 0.0
                    _losses = closed_n - wins
                    pl_ratio = ((gross_win / wins) / (gross_loss / _losses)
                                if (wins and _losses and gross_loss) else 0.0)
            except Exception as e:
                log("      （补算刚平仓那笔失败：%s）" % e)

    # ---- 参与起点之后的已实现盈亏：已在上面的滚仓链里逐笔累加（realized_since）----
    # 注意：以前这里按「每笔 base 固定本金」缩放，等于永远 1000 U 不滚 ——
    # 与用户「下一笔 1000 U 起、之后滚仓」的预期不符，已改为链式滚仓。
    # 参与之前平掉的那笔不算你的（用 >= 而不是 >：起点那天平的是上一笔）。

    # ---- 滚仓口径的账户权益（引擎原生净值，已 mark-to-market 到最新收盘）----
    eq_last = None
    for v in reversed(eq):
        if v:
            eq_last = v
            break
    comp_equity = (eq_last or E.CAPITAL) * comp_scale

    out = {
        "tag": tag, "dir": cur_sig, "cur_px": cur_px, "base": base,
        "entry_date": None, "entry_px": None, "qty": 0.0, "notional": 0.0,
        "mkt_value": 0.0, "upnl": 0.0, "upnl_pct": 0.0, "hold_days": 0, "expo": 0.0,
        "leverage": lev, "realized": realized, "closed_n": closed_n,
        "win_rate": win_rate, "pl_ratio": pl_ratio,
        "mdd": res["stats"].get("mdd", 0.0),
        "uw": res["stats"].get("max_underwater", 0),
        "adverse": res["stats"].get("short_adverse", 0.0),
        "equity": base + realized,
        # 主口径：从现在起算 + 滚仓（参与前的历史已平仓不计入，账户 = 本金 + 参与后已实现 + 当前浮盈）
        # pending=True（本轮尚未参与）时，当前这笔的浮盈不计入账户，账户就是本金
        "pending": bool(pending),
        "entry_today": False,                  # 是否「今天开盘才建仓」（供风控选对峰值窗口）
        "realized_since": realized_since,      # 参与后已平仓的累计盈亏（滚仓口径）
        "part_n": part_n,                      # 参与后已平仓的笔数
        "acc": acc,                            # 参与后的账户权益（滚仓口径，逐笔滚）
        "now_equity": base if pending else (base + realized_since),
        "now_mult": (1.0 if pending else ((base + realized_since) / base if base else 1.0)),
        # 回测全程参考
        "comp_realized": comp_equity - base, "comp_equity": comp_equity,
        "comp_qty": 0.0, "comp_notional": 0.0, "comp_mkt_value": 0.0,
        "comp_upnl": 0.0, "comp_mult": (comp_equity / base) if base else 0.0,
        "leg": ("—" if cur_sig == 0 else
                ("合约 %g× %s%s" % (lev, E.MARGIN_CN,
                                    "（多头）" if cur_sig > 0 else "（空头）")
                 if (cur_sig < 0 or E.LONG_ON_FUT) else "现货")),
        "recent": recent[-3:],
        "just_closed": just_closed,
        "ref_expo": 0.0,
        "expo_now": 0.0,
        "stop_px": None, "stop_pct": 0.0, "short_stop": 0.0, "entry_i": None,
        "liq_px": None, "margin": 0.0,
    }

    # 「今天要下单」该用的敞口 = 用最后一根已收盘 K 线的 ATR 算的那个，
    # 也就是引擎在第 n 根执行时的 expo_at(n)（= a[n-1]/close[n-1]）。
    # ⚠ 以前这里写的是 exposure_at(bars, cfg, n - 1)，取的是倒数第二根 ATR（差一天），
    #   和 btc_trade.target_of() 用的 n 不是同一个值 —— 波动率一放大，邮件与下单量就对不上
    #   （实测 2021-05-20 差 36%、2022-06-20 差 55%）。务必保持 n。
    try:
        out["expo_now"] = exposure_at(bars, cfg, n)[0]
    except Exception:
        out["expo_now"] = 0.0

    if cur_sig == 0:
        # 空仓时也给一个「下一笔进场时大概多少倍」的参考值，
        # 否则邮件会写「敞口 0.00× 进场」，看着像永远不进场。
        out["short_stop"] = float(st.get("short_stop") or 0.0)
        out["ref_expo"] = out["expo_now"]
        return out

    # ---- 当前持仓：优先用引擎里真实的那笔（止损后当天重开，成本价会变）----
    op = res.get("open")
    entry_date = None
    entry_today = False          # 是否「今天建仓」（信号在最后一根已收盘 K 线才确认）
    px_now = cur_px              # 浮盈/市值参考价：持仓中=昨收；今天开盘才建仓=今开（见下）
    if op and op["dir"] == cur_sig and 0 <= op["entry_i"] < n:
        entry_i = op["entry_i"]
        entry_px = op["entry_px"]          # 引擎里已含滑点
        entry_date = fdate(bars[entry_i]["t"])
    else:
        # 回退：引擎期末状态与当前信号不一致（期末空仓 / 持仓方向与信号相反）——
        # 这一笔就是「今天」这根 K 线开盘才成交的，成本价 = 今天的开盘价（含滑点）。
        # 覆盖两种情况：① 信号在最后一根已收盘 K 线才确认，今天建仓；
        #             ② 空头在最后一根被止损打掉、信号没变，今天按信号重进。
        # ⚠ 老代码按「信号连续段起点」反推建仓日：情况①会算成昨天的开盘价
        #   （实测 2026-10-25：邮件 81148.85 vs 应 80847.70，止损价跟着错 316 点）；
        #   情况②更糟——会翻出历史上信号段起点那根的价格，成本价/开户日期全错。
        nb_px = (next_bar or {}).get("open") or cur_px
        px_now = nb_px
        entry_px = nb_px * (1 + E.SLIP) if cur_sig > 0 else nb_px * (1 - E.SLIP)
        entry_date = fdate(next_bar["t"]) if next_bar else fdate(bars[-1]["t"] + E.DAY_MS)
        entry_i = n - 1          # 仅供下方索引；今天建仓的权益/敞口按 n 取（见下方特判）
        entry_today = True

    # 进场那天定名义：持仓中用「建仓那根」的敞口；今天建仓则用最后一根 ATR
    # （= 引擎 expo_at(n)，和下单模块 target_of / 邮件 expo_now 同一个值）。
    expo, _ = (exposure_at(bars, cfg, n) if entry_today
               else exposure_at(bars, cfg, entry_i))

    days = max(n - 1 - entry_i, 0) if not entry_today else 0

    def _upnl(q, s):
        """净浮盈：现在平掉能拿到多少（扣手续费 / 资金费）。今天建仓按今开价计，不吃隔夜跳空伪浮盈。"""
        if s > 0 and not E.LONG_ON_FUT:
            # 现货多头：买卖各 0.1% 手续费，不付资金费
            return q * px_now * (1 - E.SPOT_FEE) - q * entry_px * (1 + E.SPOT_FEE)
        fg = q * px_now * E.FUNDING_D * days
        if s > 0:
            # 合约多头：付资金费（−fg）
            return q * (px_now - entry_px) - q * px_now * E.FUT_FEE - fg
        # 合约空头：收资金费（+fg）
        return q * (entry_px - px_now) - q * px_now * E.FUT_FEE + fg

    # ---- 当前持仓的仓位尺寸：滚仓口径 ----
    # 这笔开仓时的可用权益 = 本金 + 参与后已平仓的累计盈亏（acc），
    # 名义 = acc × 敞口 → 赚了下一笔自动变大、亏了自动变小，就是滚仓。
    # 还没参与时 acc 就等于 base，与「固定 1000 U」完全一致（向后兼容）。
    notional = acc * expo
    qty = notional / entry_px if entry_px > 0 else 0.0
    upnl = _upnl(qty, cur_sig)

    # 固定本金口径的浮盈：必须用 base 定仓（不能复用上面按 acc 算的 upnl）——
    # realized 是按 base 逐笔折算的，两边口径要一致，否则「固定本金终值」混进了复利放大。
    qty_base = (base * expo) / entry_px if entry_px > 0 else 0.0
    upnl_base = _upnl(qty_base, cur_sig)

    # 全历史滚仓参考（2017 年起一路滚下来的那套，仅作「回测全程」对照）
    # 今天建仓 → 引擎在第 n 根执行，可用权益 = eq[n-1]（最后一根收盘时的净值）
    j = (n - 1) if entry_today else (entry_i - 1)
    eq_ref = eq[j] if (0 <= j < n and eq[j]) else E.CAPITAL
    comp_notional = eq_ref * expo * comp_scale
    comp_qty = comp_notional / entry_px if entry_px > 0 else 0.0
    comp_upnl = _upnl(comp_qty, cur_sig)

    out.update({
        "entry_date": entry_date, "entry_px": entry_px,
        "entry_i": entry_i,
        "entry_today": entry_today,
        "qty": qty, "notional": notional, "expo": expo,
        # 占用保证金：合约腿 = 名义/杠杆；现货多头不占保证金
        "margin": (notional / lev) if (cur_sig < 0 or E.LONG_ON_FUT) else 0.0,
        "mkt_value": qty * px_now, "upnl": upnl,
        "upnl_pct": (upnl / notional) if notional > 0 else 0.0,
        "hold_days": days,
        "equity": base + realized + upnl_base,
        # 主口径：从现在起算 + 滚仓，参与前的历史已平仓不计入。
        # pending=True → 这笔不算你的（你没参与），账户就还是本金，倍数 1.00×。
        "now_equity": base if pending else (base + realized_since + upnl),
        "now_mult": (1.0 if pending else
                     ((base + realized_since + upnl) / base if base else 0.0)),
        # 滚仓口径
        "comp_qty": comp_qty, "comp_notional": comp_notional,
        "comp_mkt_value": comp_qty * px_now, "comp_upnl": comp_upnl,
    })
    # 已实现用反推，保证「本金 + 已实现 + 浮盈 = 账户现值」三行能精确对上
    # （引擎的净值已含开仓手续费，而浮盈是「现在平掉能拿到多少」，两者差一个平仓成本）
    out["comp_realized"] = comp_equity - base - comp_upnl

    # ---- 双向止损价（第44轮补齐多头：实盘走 Algo SELL closePosition，触发价 = 成本×(1-long_stop)）----
    # 止损基准是「含滑点的成本价」，和你实际成交价一致；
    # 空头涨到 entry × (1 + short_stop) 市价买回；多头跌到 entry × (1 − long_stop) 市价卖出。
    _ss = float(st.get("short_stop") or 0.0)
    _ls = float(st.get("long_stop") or 0.0)
    out["short_stop"] = _ss
    out["long_stop"] = _ls
    if cur_sig < 0 and _ss > 0 and entry_px > 0:
        out["stop_px"] = entry_px * (1.0 + _ss)
        out["stop_pct"] = (out["stop_px"] / px_now - 1.0) if px_now > 0 else 0.0
    elif cur_sig > 0 and _ls > 0 and entry_px > 0:
        out["stop_px"] = entry_px * (1.0 - _ls)
        out["stop_pct"] = (out["stop_px"] / px_now - 1.0) if px_now > 0 else 0.0

    # ---- 爆仓线（只有合约腿才有；现货多头不存在爆仓）----
    if cur_sig != 0 and entry_px > 0:
        if cur_sig < 0:
            out["liq_px"] = entry_px * (1.0 + 1.0 / lev)     # 空头：逆行 1/lev 爆
        elif E.LONG_ON_FUT:
            out["liq_px"] = entry_px * (1.0 - 1.0 / lev)     # 合约多头：下跌 1/lev 爆
    return out


def short_risk(bars, sig, cfg, entry_px=None, entry_i=None, today_bar=None):
    """
    空头腿风控：按 L× 逐仓保守线 入场价 ×(1+1/L) 估算（实际 CROSSED 全仓由名义倍数决定，
    cap=3.0/lev=3 下全仓约 +33.2%，与逐仓 +33.3% 基本一致；用保守值告警更安全）。
    用本轮空头区间的最高价估算最大逆行与安全边际。

    entry_px / entry_i 传了就用它（止损后当天重开会改变成本价，
    按信号连续段反推会算出旧成本价，爆仓价和余量都会偏）。

    today_bar：今天开盘才建仓时传「当前未收盘那根」K 线。此时持仓区间只有今天，
    峰值必须取今天这根的高点 —— 不能取上一根已收盘 K 线的高点（那是建仓之前的行情，
    会把入场前的价格误当成持仓期间的最大逆行；实测 2026-10-25 邮件把 10-24 的
    81213.64 当成「期间最高」，而 10-25 实际高点只有 80917.26）。
    """
    lev = float(cfg["binance"]["leverage"])
    sig = regime_long(bars, sig, cfg["strategy"].get("regime_ma", E.REGIME_MA))
    sig = E.halving_blackout(bars, sig)
    sig = E.bear_bottom_short_block(bars, sig)
    line = 1.0 / lev
    if sig[-1] >= 0:
        return None
    if entry_i is None:
        i = len(bars) - 1
        while i > 0 and sig[i - 1] < 0:
            i -= 1
        entry_i = min(i + 1, len(bars) - 1)
    if entry_px is None:
        entry_px = bars[entry_i]["open"]
    if today_bar is not None and entry_px and entry_px > 0:
        # 今天建仓：持仓区间 = 今天这根，峰值取它的高点（没有就退回成本价）
        peak = max(today_bar.get("high") or entry_px, entry_px)
    else:
        peak = max(b["high"] for b in bars[entry_i:])
    adverse = 1.0 - peak / entry_px
    return {"entry_date": fdate(bars[entry_i]["t"]), "entry_px": entry_px,
            "peak": peak, "adverse": adverse, "margin": adverse + line,
            "liq_px": entry_px * (1 + line), "lev": lev, "kind": "short"}


def long_risk(bars, sig, cfg, entry_px=None, entry_i=None, today_bar=None):
    """
    合约多头腿风控：按 L× 逐仓保守线 入场价 ×(1 − 1/L) 估算（实际 CROSSED 全仓由名义倍数决定，
    cap=3.0/lev=3 下全仓约 −33.2%，与逐仓 −33.3% 基本一致；用保守值告警更安全）。
    用本轮多头区间的最低价估算最大逆行与安全边际。

    与 short_risk 完全对称：
      · adverse = 1 − 最低价/入场价（正数 = 跌了多少）
      · margin  = 1/L − adverse（还能再跌多少个百分点才爆仓）
      · 现货多头不调用本函数（没有爆仓概念）
    """
    lev = float(cfg["binance"]["leverage"])
    sig = regime_long(bars, sig, cfg["strategy"].get("regime_ma", E.REGIME_MA))
    sig = E.halving_blackout(bars, sig)
    sig = E.bear_bottom_short_block(bars, sig)
    line = 1.0 / lev
    if sig[-1] <= 0:
        return None
    if entry_i is None:
        i = len(bars) - 1
        while i > 0 and sig[i - 1] > 0:
            i -= 1
        entry_i = min(i + 1, len(bars) - 1)
    if entry_px is None:
        entry_px = bars[entry_i]["open"]
    if today_bar is not None and entry_px and entry_px > 0:
        trough = min(today_bar.get("low") or entry_px, entry_px)
    else:
        trough = min(b["low"] for b in bars[entry_i:])
    adverse = 1.0 - trough / entry_px
    return {"entry_date": fdate(bars[entry_i]["t"]), "entry_px": entry_px,
            "peak": trough, "adverse": adverse, "margin": line - adverse,
            "liq_px": entry_px * (1 - line), "lev": lev, "kind": "long"}


# ==============================================================================
# 3. 币安下单（默认关闭 + 演练）
# ==============================================================================
# 客户端与下单逻辑的唯一实现在 btc_trade.py —— 这里不重复写第二套。
# （btc_trade 在运行时 import 本模块复用信号/敞口，所以只能延迟 import，避免循环）


def _trade_state_needs_account(tst):
    """建档/异常标志里，哪些状态【必须查真实账户】才能继续。

    2026-12-25 第21轮修：补上 manual_flat_dir。它是「owned_pos 已被清掉、
    脚本判定你手动平了仓」的唯一标记 —— 漏掉它，手动平仓之后 monitor 就不再查账户：
    真实仓位被改过（手动重开 / 手动加仓 / 手动撤掉止损单）完全看不见，
    止损单也没人核对 → 仓位裸奔；邮件里的「真实账户」卡还会停留在上一次的缓存。
    2026-12-30 第44轮修：补上 long_stop_locked。多头 Algo 止损触发后 owned_pos /
    reentry_due / manual_flat_dir 全清，若信号未翻转则 _need_account=False →
    不查账户、不跑 long_stop_lock_guard、邮件仍显示旧持仓，锁仓状态无法正确推进。
    """
    t = tst or {}
    return bool(t.get("last_error") or t.get("owned_pos") or t.get("last_manual_guard")
                or t.get("reentry_due") or t.get("manual_flat_dir")
                or t.get("long_stop_locked"))


def _merge_state_for_skip(state, disk, bar_date):
    """本机另一副本已就这根日线发过信时的 state 合并（2026-12-25 第21轮修）。

    旧代码「整份跳过保存」：本副本的 participating / participate_from / position /
    acct_cache 永远不落盘 → 参与起点每天被重新推导（账户现值停在本金附近、不滚仓），
    而且 last_mailed_bar 不落盘 → 稍后重跑会把这根日线再发一遍（重复邮件）。
    但直接落盘又会用「启动时加载的旧 state」盖掉对方刚写的 last_mailed_bar。
    现在：重新读磁盘上的 state 合并，发信标记以磁盘上的为准，其余字段用本次结果覆盖。
    """
    merged = dict(disk or {})
    for k, v in (state or {}).items():
        if k not in ("last_mailed_bar", "last_mail_at"):
            merged[k] = v
    merged["last_mailed_bar"] = bar_date
    merged["last_mail_at"] = (disk or {}).get("last_mail_at") or fdt()
    return merged


def _stop_trigger_price(entry, ss, tick=0.0, side="short"):
    """止损触发价：**与 btc_trade.sync_stop_order 完全同一算法**
    空头：实盘成本价 × (1 + short_stop) 向上取整到 tickSize；
    多头：实盘成本价 × (1 − long_stop) 向下取整到 tickSize（第44轮补齐双向）。
    邮件里写的价格必须和交易所真正挂着的那张单是同一个数，否则手动挂单会挂错价。"""
    try:
        e = float(entry or 0.0)
        if e <= 0:
            return 0.0
        want = e * (1.0 + float(ss or 0.0)) if side == "short" else e * (1.0 - float(ss or 0.0))
        t = float(tick or 0.0)
        if t > 0:
            want = (math.ceil(want / t) if side == "short" else math.floor(want / t)) * t
        return want
    except Exception:
        return 0.0


def _fut_tick(cfg):
    """合约价格档位 tick：读本地 24h 规则缓存，不额外请求交易所（省 API 权重）。"""
    try:
        import btc_trade as T           # 延迟 import，避免循环依赖（与本文件其它函数一致）
        b = cfg.get("binance") or {}
        tk = "test" if strict_bool(b.get("use_testnet"), "binance.use_testnet",
                                   default=False) else "live"
        ck = "%s:futures:%s" % (tk, b.get("symbol") or "BTCUSDT")
        with open(T.RULES_CACHE, encoding="utf-8") as f:
            cache = json.load(f)
        tick = T.to_float((cache.get(ck) or {}).get("tick"), 0.0)
        return tick if tick > 0 else 0.0
    except Exception:
        return 0.0


# ---- 4 年减半周期 · 加U日历（第51轮新增，strategy.cycle_calendar 可关）----
# 历史三个完整周期的统计（以各次减半日 H 为锚，30.44 天/月）：
#   顶：H+12.5m（2013）、H+17.3m（2017-12）、H+18m（2021-11）→ 集中在 H+11~H+18
#   底：H+29.2m（2018-12）、H+30.3m（2022-11）→ 底 ≈ H+30，即下一轮的 H-17m
# 由此把一个周期切成 4 个窗口（[start, end) 月，相对减半日）。
# 只做「资金安排」提醒（提前把 U 加进账户），不影响任何交易信号/仓位逻辑。
CYCLE_WINDOWS = (
    # (名称, start月, end月, 表格短动作, 卡片完整建议, 是否加U窗)
    ("底部积累期", -17.0, -6.0, "分批加U建仓",
     "💰 建议分批加U：历史两次大底（2018-12、2022-11）都在减半前约 17 个月，"
     "此段逢低分批把资金加进账户，等信号进场", True),
    ("爆发主升期", -6.0, 11.0, "加U跟涨",
     "💰 建议提前加U：减半前 6 个月到减半后 11 个月是历史主升段，多头腿吃行情，资金提前备足", True),
    ("顶部风险期", 11.0, 17.0, "不加U·逢高落袋",
     "⛔ 不建议加U追高：历史顶部集中在减半后 11–18 个月（2017-12、2021-11），"
     "此段逢高落袋、严等信号，不做新增资金", False),
    ("暴跌熊市期", 17.0, 30.0, "加U备空头保证金",
     "💰 建议提前加U备空头保证金：减半后 17–30 月是大跌高发期（= 策略禁多窗），"
     "空头腿活跃，资金备足接空头信号", True),
)
_CYCLE_MONTH = 30.44 * E.DAY_MS            # 与 E.halving_months_since 同一个月定义


def _cycle_txt(s):
    """第49轮修：禁多窗设为 0/0 关闭时，不再在日历文案里谎称「= 策略禁多窗」。"""
    if (E.HALVING_BLACKOUT_START, E.HALVING_BLACKOUT_END) == (0, 0):
        return s.replace("（= 策略禁多窗）", "").replace("（= 禁多窗起点）", "")
    return s

# ---- 周期关键事件/区域提醒（第52轮新增，第53/54轮按用户反馈调整）----
# 用户明确：核心是**牛顶、熊底两个时间点/区域**——牛顶给明确日期（单日事件），
# 熊底保持区域（区间内每天提醒）。单日事件 = 前后 7 天提醒。
# ⚠ 「暴跌段开始（H+17m）」已删：与暴跌熊市期窗口切换提醒同日重复。
# (start月, end月, 名称, 一句话说明, 加U+方向提示；start==end 表示单日事件)
CYCLE_EVENTS = (
    (0.0, 0.0, "减半日",
     "供给减半，历史上减半后 17~18 个月见顶",
     "💰 提前加U备足；方向：主升段环境，多头信号（金叉+站上均线）出现即跟多"),
    (17.0, 17.0, "牛顶日",
     "历史顶都在减半后 17~18 个月：2017-12（+17.3 月）、2021-11（+18 月）、本轮 2025-10（+17.7 月）；顶后进入约 12 个月暴跌期（= 禁多窗起点）",
     "⛔ 不加U追多，多头分批落袋；💰 同时提前加U备空头保证金准备做空；方向：等 EMA 死叉做空信号开空，不提前裸空、不抄底"),
    (29.0, 31.0, "熊底区域",
     "历史大底都在减半后 29–31 个月（2018-12、2022-11），= 下一轮减半前约 17 个月",
     "💰 熊底区域是重点加U窗口：分批把资金加进账户；方向：空头信号出现照做，同时开始留意新一轮做多机会"),
)
_EVENT_DAYS = 7                            # 单日事件前 7 天 ~ 后 7 天内每天提醒；区域事件开始前 7 天预告


def _cycle_events(now_ms):
    """周期关键事件/区域提醒。
    返回 [(kind, delta_days, 名称, 区间str, 说明, 建议)]：
      kind='day'    单日事件，|delta| <= 7；
      kind='zone_in'  即将进入区域（区域开始前 0~7 天）；
      kind='zone'     区域进行中（每天提醒，含剩余天数）。
    无匹配返回空列表。"""
    step = E.HALVING_EXTRAPOLATE_DAYS * E.DAY_MS
    dates = list(E.HALVING_DATES_UTC)
    horizon = now_ms + 1461 * E.DAY_MS
    while dates[-1] < horizon + 31.0 * _CYCLE_MONTH:
        dates.append(dates[-1] + step)
    out = []
    for h in dates:
        for m0, m1, nm, brief, adv in CYCLE_EVENTS:
            s, e = h + m0 * _CYCLE_MONTH, h + m1 * _CYCLE_MONTH
            if m0 == m1:                                   # 单日事件
                d = int(round((s - now_ms) / float(E.DAY_MS)))
                if abs(d) <= _EVENT_DAYS:
                    out.append(("day", d, nm, E.fdate(s), _cycle_txt(brief), _cycle_txt(adv)))
            else:                                          # 区域事件
                ds = int(round((s - now_ms) / float(E.DAY_MS)))
                de = int(round((e - now_ms) / float(E.DAY_MS)))
                rng = "%s ~ %s" % (E.fdate(s), E.fdate(e))
                if 0 <= ds <= _EVENT_DAYS:
                    out.append(("zone_in", ds, nm, rng, _cycle_txt(brief), _cycle_txt(adv)))
                elif ds < 0 <= de:
                    out.append(("zone", de, nm, rng, _cycle_txt(brief), _cycle_txt(adv)))  # delta=剩余天数
    out.sort(key=lambda x: (x[0] != "zone", x[1]))          # 进行中的排最前
    return out


def _cycle_windows(now_ms):
    """4 年减半周期日历。返回 (当前窗口, 下一窗口, 未来窗口行, 下次减半 ms)。

    减半锚点复用 E.HALVING_DATES_UTC + HALVING_EXTRAPOLATE_DAYS 外推（与
    halving_months_since 同源），实际减半日确定后更新那张表即可整体校准。
    窗口行 = (start_ms, end_ms, 名称, 短动作, 是否加U窗)，覆盖 now 往后 4 年。
    """
    step = E.HALVING_EXTRAPOLATE_DAYS * E.DAY_MS
    dates = list(E.HALVING_DATES_UTC)
    horizon = now_ms + 1461 * E.DAY_MS              # 展示视野：未来 4 年
    while dates[-1] < horizon + 17.0 * _CYCLE_MONTH:  # 保证最后锚点的 H-17m 窗口也生成
        dates.append(dates[-1] + step)
    next_h = next((d for d in dates if d > now_ms), None)
    raw = []
    for h in dates:
        for nm, m0, m1, short, adv, fund in CYCLE_WINDOWS:
            s, e = h + m0 * _CYCLE_MONTH, h + m1 * _CYCLE_MONTH
            if e <= now_ms - 366 * E.DAY_MS:        # 一年前的旧窗口不进表
                continue
            raw.append([s, e, nm, _cycle_txt(adv), short, fund])
    raw.sort(key=lambda x: x[0])
    # 相邻窗口交叠裁齐：底部积累 [H-17m, H-6m) 与前一轮暴跌熊市 [.., H+30m) 有约 0.3 月交叠
    for i in range(1, len(raw)):
        if raw[i][0] < raw[i - 1][1]:
            raw[i][0] = raw[i - 1][1]
    cur = nxt = None
    rows = []
    for s, e, nm, adv, short, fund in raw:
        w = {"name": nm, "start": s, "end": e, "advice": adv, "fund": fund}
        if s <= now_ms < e and cur is None:
            cur = w
        elif s > now_ms and nxt is None:
            nxt = w
        if e > now_ms and s < horizon:
            rows.append((s, e, nm, short, fund))
    return cur, nxt, rows, next_h


def build_order_plan(pos, cfg, binance, price, snap=None, no_account=False):
    """
    根据目标持仓生成「要做什么」的计划（不执行），供邮件和日志展示。

    ⚠ 动作的唯一实现是 btc_trade.build_actions()，这里只把动作翻译成中文短句。
      以前这里自己算过一遍（equity 漏掉合约账户里的 USDT、不处理现货⇄合约划转、
      平仓方向写死成买入），会出现「邮件说 A、实际下单做 B」的两套逻辑，已合并。
    """
    b = cfg["binance"]
    symbol = b["symbol"]
    base = symbol.replace("USDT", "")
    actions, notes = [], []
    sig = pos["dir"]

    # 尚未开始参与：当前这笔不计入账户，也不需要任何操作
    if pos.get("pending"):
        cap = float(cfg["strategy"].get("exposure_cap", 1.0))
        if sig == 0:
            jc = pos.get("just_closed")
            if jc:
                actions.append("上一笔（%s 开的%s）已在 %s 开盘平仓，你没有实际持仓，"
                               "这笔盈亏不计入账户。"
                               % (jc["entry_date"], sig_text(jc["dir"]), jc["exit_date"]))
            actions.append("当前空仓，本轮无需操作。邮件推演从下一笔信号起按本金 %.0f USDT "
                           "× 届时敞口（现在算约 %.2f×，上限 %.2f×）开始滚仓；"
                           "真实下单按币安账户实际权益 × 敞口计算，与推演本金无关。"
                           % (pos["base"], pos.get("ref_expo") or 0.0, cap))
            if pos.get("short_stop"):
                actions.append("若下一笔是做空，止损价 = 届时成本价 × %.2f（逆行 %.0f%% 市价买回）；"
                               "真开空那天邮件会直接给出具体价格，照着挂止损市价单即可。"
                               % (1.0 + pos["short_stop"], pos["short_stop"] * 100.0))
        else:
            actions.append("本轮不参与：当前这笔（%s 开的%s）你没有实际持仓，不计入账户。"
                           % (pos.get("entry_date") or "—", sig_text(sig)))
            actions.append("等信号翻转后，邮件推演按本金 %.0f USDT × 届时敞口（现在算约 %.2f×）起算；"
                           "真实下单按币安账户实际权益 × 敞口计算，与推演本金无关。"
                           % (pos["base"], pos.get("expo_now") or pos["expo"] or 0.0))
        if not binance.has_keys():
            notes.append("未配置币安 API Key → 跳过仓位核对，只给目标方向。")
        return actions, notes

    if not binance.has_keys():
        notes.append("未配置币安 API Key → 跳过仓位核对，只给目标方向。")
        actions.append("目标：%s（%s）" % (sig_text(sig), pos["leg"]))
        if sig != 0:
            actions.append("参考成本价 %.2f，当前 %.2f，浮动盈亏 %s USDT（%s）"
                           % (pos["entry_px"], pos["cur_px"], money(pos["upnl"]),
                              pct(pos["upnl_pct"])))
            actions.append("应持 %.6f BTC（名义 %.2f USDT，敞口 %.2f×）"
                           % (pos["qty"], pos["notional"], pos["expo"]))
            if pos.get("stop_px"):
                # 与 preview / sync_stop_order 同算法取整到 tickSize，否则邮件上
                # 写的价可能根本挂不上；此处无 API Key，只能用推演成本价，明确标注。
                _side = "short" if sig < 0 else "long"
                _sp = float(cfg["strategy"].get("short_stop" if sig < 0 else "long_stop") or 0.0)
                _disp = _stop_trigger_price(pos["entry_px"], _sp, _fut_tick(cfg), _side) \
                    or pos["stop_px"]
                if sig < 0:
                    actions.append("【要挂的止损单·推演参考】方向：买入平空 · 触发价 %.2f · 止损市价单"
                                   "（推演成本价 %.2f × %.2f，即逆行 %.0f%%）"
                                   % (_disp, pos["entry_px"],
                                      1.0 + pos["short_stop"], pos["short_stop"] * 100.0))
                else:
                    actions.append("【要挂的止损单·推演参考】方向：卖出平多 · 触发价 %.2f · 止损市价单"
                                   "（推演成本价 %.2f × %.2f，即逆行 %.0f%%，等信号翻转再开）"
                                   % (_disp, pos["entry_px"],
                                      1.0 - pos["long_stop"], pos["long_stop"] * 100.0))
        return actions, notes

    if no_account:
        # 非必要不查账户（省 API 权重）：没有信号变化时只按回测推演给说明，
        # 不调用 snapshot / openOrders 等账户接口。
        notes.append("本轮无信号变化，未查询币安账户（省 API 权重）；以下为按回测推演的参考。")
        try:
            import btc_trade as _T
            _mfd = (_T.load_trade_state() or {}).get("manual_flat_dir")
        except Exception:
            _mfd = None
        if _mfd and int(_T.to_float(_mfd)) == sig and sig != 0:
            actions.append("⏸ 你此前手动平掉了%s仓位：当前保持空仓、不自动买回，等信号翻转后恢复。"
                           % ("空头" if sig < 0 else "多头"))
            return actions, notes
        if sig == 0:
            actions.append("当前空仓（信号 0），本轮无需操作。")
        else:
            actions.append("维持%s，本轮无需调仓。" % sig_text(sig))
            if pos.get("entry_px"):
                actions.append("参考成本价 %.2f，当前 %.2f，浮动盈亏 %s USDT（%s）"
                               % (pos["entry_px"], pos["cur_px"],
                                  money(pos["upnl"]), pct(pos["upnl_pct"])))
            if pos.get("stop_px"):
                # 双向 + 与 sync_stop_order 同算法取整到 tickSize（省权重路径没有
                # 实盘成本价，只能按推演成本价给参考，文案明确标「参考」）。
                _side = "short" if sig < 0 else "long"
                _sp = float(cfg["strategy"].get("short_stop" if sig < 0 else "long_stop") or 0.0)
                _disp = _stop_trigger_price(pos["entry_px"], _sp, _fut_tick(cfg), _side) \
                    or pos["stop_px"]
                if sig < 0:
                    actions.append("【止损参考·推演】买入平空 · 触发价 %.2f（逆行 %.0f%% 市价买回）"
                                   % (_disp, pos["short_stop"] * 100.0))
                else:
                    actions.append("【止损参考·推演】卖出平多 · 触发价 %.2f"
                                   "（逆行 %.0f%%，触发后等信号翻转再开）"
                                   % (_disp, pos["long_stop"] * 100.0))
        return actions, notes

    import btc_trade as T
    try:
        # ⚠ 这里必须传「今天该用的敞口」expo_now，不能传 pos["expo"]。
        #   pos["expo"] 是**这笔开仓时**的敞口（用来算当前持仓名义/浮盈），
        #   而预览「今天要下多少单」应该和 btc_trade.target_of() 一致（用最新 ATR）。
        #   以前传 pos["expo"] → 空仓时是 0、持仓中途波动率变了也不更新，
        #   导致邮件「执行计划」写的数量和一键下单.bat 实际算的不一样。
        snap, acts, pnotes = T.preview(cfg, binance, sig,
                                       pos.get("expo_now") or pos["expo"] or 0.0,
                                       price, sig_text(sig), snap=snap)
    except Exception as e:
        notes.append("读取账户失败：%s → 跳过下单" % e)
        return actions, notes

    if E.LONG_ON_FUT:
        # 双腿走合约：现货账户不参与，写出来只会让人以为「还有一笔钱没算」
        notes.append("账户构成：合约账户 %.2f + 浮盈 %+.2f = 权益 %.2f USDT"
                     % (snap["fut_wallet"], snap["fut_upnl"], snap["equity"]))
    else:
        notes.append("账户构成：现货 USDT %.2f + 现货 %s %.6f（%.2f USDT）"
                     "+ 合约账户 %.2f + 浮盈 %+.2f = 权益 %.2f USDT"
                     % (snap["usdt_total"], base, snap["spot_qty"], snap["spot_val"],
                        snap["fut_wallet"], snap["fut_upnl"], snap["equity"]))
    notes.extend(pnotes)
    actions = [a["text"] for a in acts] or ["已与目标对齐，本轮无需操作"]

    # 第45轮修：多头止损锁仓中 / 用户手动平仓后保持空仓时，不能再提示「要挂止损单」——
    # 账户里没有仓位，照着挂会留下孤儿 SELL closePosition 单，下次开空可能被误平。
    try:
        _tst_p = T.load_trade_state() or {}
    except Exception:
        _tst_p = {}
    _locked_now = bool(sig > 0 and _tst_p.get("long_stop_locked")
                       and int(T.to_float(_tst_p.get("long_stop_locked_sig"), 0)) == int(sig))
    _manual_flat_now = bool(sig != 0 and _tst_p.get("manual_flat_dir")
                            and int(T.to_float(_tst_p.get("manual_flat_dir"))) == int(sig))
    _skip_stop_hint = _locked_now or _manual_flat_now
    if _skip_stop_hint:
        # 账户实际空仓（多头止损锁仓中 / 用户手动平仓后的静默期）：
        # 执行计划已不提示挂单，但邮件详情卡的 stop_row 只看 pos["stop_px"]，
        # 仍会显示「止损价…跌到此价市价卖出」→ 照着挂会留孤儿条件单。
        # 这里统一清掉，让详情卡与执行计划口径一致。
        pos["stop_px"] = None

    # ⚠ 止损价必须按「实盘成本价」算，不能按引擎推演价：
    #   加仓（--rebalance）后交易所的成本价会变成加权平均（实测 80847 → 77743），
    #   而 derive_position 只知道引擎推演的入场价。按引擎价挂止损，
    #   实际止损幅度会从 5% 变成 9.2% —— 风控等于失效。
    #   第44轮补齐多头双向（SELL closePosition，成本×(1-long_stop) 向下取整）。
    _real_entry = T.to_float(snap.get("fut_entry"))
    if not _skip_stop_hint and sig != 0 and pos.get("stop_px"):
        _side = "short" if sig < 0 else "long"
        _sp = float(cfg["strategy"].get("short_stop" if sig < 0 else "long_stop") or 0.0)
        _old_stop = pos["stop_px"]
        # ⚠ 止损触发价必须与 btc_trade.sync_stop_order 真正挂单的算法完全一致：
        #   ① 用【实盘成本价】（交易所 entryPrice），不是引擎推演价；
        #   ② 空头向上 / 多头向下取整到 tickSize（差一档就挂不上，或挂到错误档位）。
        _disp_entry = pos.get("entry_px")
        _want = _old_stop
        if _real_entry > 0:
            _want = _stop_trigger_price(_real_entry, _sp, _fut_tick(cfg), _side)
            _disp_entry = _real_entry
        pos["stop_px"] = _want
        # 距现价的百分比也要跟着重算，否则详情卡会显示旧的「距现价 -12%」
        pos["stop_pct"] = ((pos["stop_px"] / price - 1.0) if price > 0 else 0.0)
        pos["entry_px_real"] = _real_entry
        if _real_entry > 0 and abs(_real_entry / (pos.get("entry_px") or _real_entry) - 1.0) > 0.0001:
            notes.append("⚠ 止损价已按【实盘成本价】%.2f 重算为 %.2f"
                         "（若按引擎推演价 %.2f 会算成 %.2f，偏差 %.1f%%）→ 请按 %.2f 挂单。"
                         % (_real_entry, pos["stop_px"], pos.get("entry_px") or 0.0, _old_stop,
                            abs(_old_stop - pos["stop_px"]) / (pos["stop_px"] or 1.0) * 100.0,
                            pos["stop_px"]))

    if not _skip_stop_hint and sig != 0 and pos.get("stop_px"):
        _disp_entry2 = pos.get("entry_px_real") or pos.get("entry_px")
        if sig < 0:
            actions.append("【要挂的止损单】方向：买入平空 · 触发价 %.2f · 类型：止损市价单"
                           "（成本价 %.2f × %.2f，即逆行 %.0f%%）"
                           % (pos["stop_px"], _disp_entry2, 1.0 + pos["short_stop"],
                              pos["short_stop"] * 100.0))
        else:
            actions.append("【要挂的止损单】方向：卖出平多 · 触发价 %.2f · 类型：止损市价单"
                           "（成本价 %.2f × %.2f，即逆行 %.0f%%，触发后等信号翻转再开）"
                           % (pos["stop_px"], _disp_entry2, 1.0 - pos["long_stop"],
                              pos["long_stop"] * 100.0))
    return actions, notes


def execute_plan(pos, cfg, binance, price, live, bar_date=None, sig_label=None):
    """
    真正下单 —— **唯一实现是 btc_trade.execute()**，本函数只做转调。
    （这样「每日检测 --live」和「一键下单.bat」走的是同一段代码，不会出现两套逻辑。）
    """
    b = cfg["binance"]
    if not (strict_bool(b.get("enabled"), "binance.enabled", default=False) and live):
        return ["未启用真实下单（需配置 enabled=true 且命令行加 --live）"]
    if not binance.has_keys():
        return ["缺少 API Key，取消下单"]

    import btc_trade as T                      # 延迟 import，避免循环依赖
    # 下单前配置合法性闸：和 btc_trade.main() 同一套检查，防止改错参数静默下错仓
    _bad = T.config_problems(cfg)
    if _bad:
        return ["✘ 配置不合法，取消下单（怕下错仓）："] + ["   · " + x for x in _bad]
    if bar_date is None:
        bar_date = fdt()[:10]
    if sig_label is None:
        sig_label = sig_text(pos["dir"])

    try:
        # 同 build_order_plan：敞口用「今天该用的」expo_now，和 btc_trade.main() 一致
        ok, rounds, snap = T.execute(cfg, binance, pos["dir"],
                                     pos.get("expo_now") or pos["expo"] or 0.0,
                                     price, bar_date, sig_label, live=True,
                                     allow_stop_reentry=bool(pos.get("entry_today")))
        out = []
        for rd in rounds:
            # 持仓归属守卫轮只报警、不介入，不叠加 ✔/✘（避免误读成下单成功或失败）
            if rd.get("guard"):
                for a in rd["actions"]:
                    out.append(a["text"])
                continue
            mark = "✘ " if rd.get("failed") else "✔ "
            for a in rd["actions"]:
                out.append(mark + a["text"])
            if rd.get("failed"):
                out.append("   └ 失败原因：%s" % rd["failed"])
        if not out:
            out.append("✔ 已对齐，无需操作")
        elif not ok:
            out.append("✘ 未完全对齐（见 trade_log.csv），请检查后重跑")
        return out
    except T.TradeLockBusy as e:
        # 另一个下单进程（多半是手动双击的一键下单）正在跑 —— 绝不并发下单
        return ["✘ 跳过下单：%s。等它结束后重跑本命令即可。" % e]
    except Exception as e:
        return ["✘ 下单过程中出错，已停止：%s" % e]


# ==============================================================================
# 4. 邮件（手机优先的表格版）
# ==============================================================================
def _money_cell(v):
    c = C_UP if v > 0 else (C_DOWN if v < 0 else C_MUTED)
    return '<span style="color:%s;font-weight:700">%s</span>' % (c, money(v))


def _pct_cell(v):
    c = C_UP if v > 0 else (C_DOWN if v < 0 else C_MUTED)
    return '<span style="color:%s;font-weight:700">%s</span>' % (c, pct(v))


def _code_version():
    """
    三个核心文件里「最新的那个」修改时间。

    以前只标 btc_monitor.py，但影响结果的还有 btc_strategy.py（费率/波动率目标/引擎）
    和 btc_trade.py（下单逻辑）—— 只标一个的话，两台机器版本不一致时看邮件底部会误判
    「明明一样啊」，实际上策略参数已经不同了。
    """
    ts = []
    for fn in ("btc_monitor.py", "btc_strategy.py", "btc_trade.py"):
        p = os.path.join(HERE, fn)
        try:
            ts.append(os.path.getmtime(p))
        except Exception:
            pass
    if not ts:
        return "?"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(max(ts)))


def real_account_card(cfg, bnc, price, snap=None, queried=True, cache=None):
    """
    生成「真实账户」卡片：直接读币安子账户的权益/持仓/挂单 + 本地成交日志。
    用户要的是「对应账户真实余额和记录」，不是 base_capital_usdt 那套虚拟推演。
    ⚠ 任何读取失败都必须优雅降级（卡片写「读取失败」），绝不能让邮件发不出来 ——
      每日邮件是主功能，真实账户展示只是附加信息。
    ⚠ queried=False（本轮无信号变化，没查账户）：不调用任何币安接口，用上次缓存的
      快照展示并标明「上次查询」，省 API 权重（用户要求：非必要不查币安数据）。
    """
    def _box(title, body, color="#1c2833"):
        return ('<div style="background:#f7fbff;border:1px solid #d6e4f0;border-radius:12px;'
                'padding:14px 16px;margin-top:12px">'
                '<div style="font-size:14px;font-weight:700;color:%s;margin-bottom:9px">%s</div>'
                '%s</div>' % (color, title, body))

    if bnc is None or not getattr(bnc, "has_keys", lambda: False)():
        return _box("真实账户（币安子账户）",
                    '<div style="color:%s;font-size:12.5px">未配置 API Key，无法读取真实账户。</div>'
                    % C_MUTED)

    if not queried:
        def _f(v):
            try:
                return float(v or 0.0)
            except Exception:
                return 0.0
        if cache and cache.get("at"):
            _eq, _av = _f(cache.get("equity")), _f(cache.get("available"))
            _amt, _ent, _up = _f(cache.get("fut_amt")), _f(cache.get("fut_entry")), _f(cache.get("fut_upnl"))
            if abs(_amt) < 1e-9:
                pos_txt, pos_color = "空仓", C_MUTED
            else:
                side = "做多" if _amt > 0 else "做空"
                pos_txt = "%s %.4f BTC（成本 %.2f，浮盈 %+.2f U）" % (
                    side, abs(_amt), _ent, _up)
                pos_color = C_UP if _up >= 0 else C_DOWN
            body = (
                '<table role="presentation" style="width:100%%;border-collapse:collapse;font-size:13px">'
                '<tr><td style="padding:5px 2px;color:%s">账户权益</td>'
                '<td style="padding:5px 2px;text-align:right;font-weight:700;color:#1c2833">%.2f USDT</td></tr>'
                '<tr><td style="padding:5px 2px;color:%s">合约持仓</td>'
                '<td style="padding:5px 2px;text-align:right;font-weight:700;color:%s">%s</td></tr>'
                '<tr><td style="padding:5px 2px;color:%s">可用保证金</td>'
                '<td style="padding:5px 2px;text-align:right;color:#3d566e">%.2f USDT</td></tr>'
                '</table>'
                '<div style="color:%s;font-size:11.5px;margin-top:8px">'
                '上次查询：%s（本轮无信号变化，未再查账户 · 省 API 权重）</div>'
                % (C_MUTED, _eq, C_MUTED, pos_color, pos_txt, C_MUTED, _av,
                   C_MUTED, cache.get("at")))
            return _box("真实账户（币安子账户 · 上次查询）", body)
        return _box("真实账户（币安子账户）",
                    '<div style="color:%s;font-size:12.5px">本轮无信号变化，未查询币安账户（省 API 权重）。</div>'
                    % C_MUTED)

    import btc_trade as T
    # ---- 账户快照（权益 / 持仓 / 挂单）----
    try:
        if snap is None:
            snap = T.snapshot(bnc, price)
        eq = snap["equity"]
        amt = snap["fut_amt"]
        entry = snap.get("fut_entry") or 0.0
        upnl = snap.get("fut_upnl") or 0.0
        avail = snap.get("available") or 0.0
        if abs(amt) < 1e-9:
            pos_txt = "空仓"
            pos_color = C_MUTED
        else:
            side = "做多" if amt > 0 else "做空"
            pos_txt = "%s %.4f BTC（成本 %.2f，浮盈 %+.2f U）" % (
                side, abs(amt), entry, upnl)
            pos_color = C_UP if upnl >= 0 else C_DOWN
        try:
            oo = bnc.fut_open_orders()
            n_oo = len(oo) if oo else 0
        except Exception:
            n_oo = None
        oo_txt = ("%d 笔" % n_oo) if n_oo is not None else "读取失败"
        acct_rows = (
            '<table role="presentation" style="width:100%%;border-collapse:collapse;font-size:13px">'
            '<tr><td style="padding:5px 2px;color:%s">账户权益</td>'
            '<td style="padding:5px 2px;text-align:right;font-weight:700;color:#1c2833">%.2f USDT</td></tr>'
            '<tr><td style="padding:5px 2px;color:%s">合约持仓</td>'
            '<td style="padding:5px 2px;text-align:right;font-weight:700;color:%s">%s</td></tr>'
            '<tr><td style="padding:5px 2px;color:%s">可用保证金</td>'
            '<td style="padding:5px 2px;text-align:right;color:#3d566e">%.2f USDT</td></tr>'
            '<tr><td style="padding:5px 2px;color:%s">挂单（止损等）</td>'
            '<td style="padding:5px 2px;text-align:right;color:#3d566e">%s</td></tr>'
            '</table>'
            % (C_MUTED, eq, C_MUTED, pos_color, pos_txt, C_MUTED, avail, C_MUTED, oo_txt))
    except Exception as e:
        acct_rows = ('<div style="color:%s;font-size:12.5px">账户读取失败：%s</div>'
                     % (C_MUTED, str(e)[:160]))

    # ---- 真实成交记录（trade_log.csv 最近 5 笔）----
    try:
        import csv
        log_path = getattr(T, "TRADE_LOG", "")
        rows = []
        if log_path and os.path.exists(log_path) and os.path.getsize(log_path) > 0:
            with open(log_path, "r", encoding="utf-8-sig", newline="") as f:
                all_rows = list(csv.reader(f))
            rows = all_rows[1:] if all_rows else []   # 去表头
        if rows:
            tails = rows[-5:]
            tr = "".join(
                '<tr><td style="padding:4px 3px;font-size:12px;color:#3d566e">%s</td>'
                '<td style="padding:4px 3px;font-size:12px;color:#3d566e">%s</td>'
                '<td style="padding:4px 3px;font-size:12px;color:#3d566e;text-align:right">%s</td></tr>'
                % ((r[0] if len(r) > 0 else ""),
                   (r[3] if len(r) > 3 else ""),
                   (r[10] if len(r) > 10 else ""))
                for r in tails)
            trade_rows = ('<table role="presentation" style="width:100%%;border-collapse:collapse">'
                          '%s</table>' % tr)
        else:
            trade_rows = ('<div style="color:%s;font-size:12.5px">暂无成交记录（策略尚未下过单）</div>'
                          % C_MUTED)
    except Exception as e:
        trade_rows = ('<div style="color:%s;font-size:12.5px">成交记录读取失败：%s</div>'
                      % (C_MUTED, str(e)[:120]))

    body = acct_rows + ('<div style="font-size:12.5px;font-weight:700;color:#1c2833;'
                        'margin:11px 0 5px">真实成交记录（最近 5 笔）</div>' + trade_rows)
    return _box("真实账户（币安子账户 · API 实时）", body)


def build_mail_html(res):
    cfg = res["cfg"]
    sym = cfg["strategy"]["symbol"]
    pos = res["position"]            # 唯一方案的当前持仓
    changes = res["changes"]         # 是否发生仓位变化（0 或 1 条）
    pending = bool(pos.get("pending"))   # True = 这笔用户没参与，不计入账户
    rma = cfg["strategy"].get("regime_ma", E.REGIME_MA)
    regime_txt = ("SMA%d 只约束多头（收盘价在均线下方时不开多、空头照做）" % int(rma)
                  if rma else "无长期均线过滤")
    # 熊底禁空状态（第52轮）：生效中就在邮件规则行里带一句，让「为什么不做空」看得见。
    _bb = res.get("bear_bottom")
    if _bb and _bb.get("active"):
        regime_txt += ("；熊底已确认（%s 距峰回撤 %.0f%%）→ 禁空至 %s 恢复"
                       % (_bb["trig"], _bb["dd"] * 100, _bb["until"]))
    # 均线周期从配置取，别硬编码 10/30 —— 改了 primary_set 后标题/卡片要跟着变
    _pset = cfg["strategy"].get("primary_set") or [10, 30]
    try:
        _fast, _slow = int(_pset[0]), int(_pset[1])
    except Exception:
        _fast, _slow = 10, 30
    _ss = float(cfg["strategy"].get("short_stop") or 0.0)
    _ls = float(cfg["strategy"].get("long_stop") or 0.0)
    if _ss > 0 and _ls > 0:
        stop_txt = ("空头逆行 %.0f%% 市价买回（immediate 重进）；"
                    "多头下跌 %.0f%% 市价卖出（锁仓等信号翻转再开）；其余靠信号反转出场"
                    % (_ss * 100, _ls * 100))
    elif _ss > 0:
        stop_txt = ("空头逆行 %.0f%% 即市价买回平仓（止损单），多头不设止损；"
                    "其余靠信号反转出场" % (_ss * 100))
    elif _ls > 0:
        stop_txt = "多头下跌 %.0f%% 即市价卖出，空头不设止损；其余靠信号反转出场" % (_ls * 100)
    else:
        stop_txt = "不设固定止盈止损，只靠信号反转出场"

    def pos_row(p, label):
        if p["dir"] == 0:
            return ('<tr>'
                    '<td style="padding:11px 4px;border-bottom:1px solid #eef1f5;font-size:13px">%s</td>'
                    '<td style="padding:11px 4px;border-bottom:1px solid #eef1f5;text-align:center;'
                    'font-size:13px;color:%s">空仓</td>'
                    '<td colspan="3" style="padding:11px 4px;border-bottom:1px solid #eef1f5;'
                    'text-align:center;color:#8a9aab;font-size:12.5px">当前无持仓</td></tr>'
                    % (label, C_MUTED))
        c = sig_color(p["dir"])
        return ('<tr>'
                '<td style="padding:11px 4px;border-bottom:1px solid #eef1f5;font-size:13px">%s</td>'
                '<td style="padding:11px 4px;border-bottom:1px solid #eef1f5;text-align:center;'
                'font-size:13px;font-weight:700;color:%s">%s</td>'
                '<td style="padding:11px 4px;border-bottom:1px solid #eef1f5;text-align:right;'
                'font-size:12.5px">%.2f</td>'
                '<td style="padding:11px 4px;border-bottom:1px solid #eef1f5;text-align:right;'
                'font-size:12.5px">%.2f</td>'
                '<td style="padding:11px 4px;border-bottom:1px solid #eef1f5;text-align:right;'
                'font-size:12.5px;white-space:nowrap">%s<br><span style="font-size:11.5px">%s</span></td>'
                '</tr>'
                % (label, c, sig_text(p["dir"]), p["entry_px"], p["cur_px"],
                   _money_cell(p["upnl"]), _pct_cell(p["upnl_pct"])))

    # ---------- 顶部横幅：未参与 / 变更 / 不变 ----------
    if pending:
        _jc = pos.get("just_closed")
        if pos["dir"] == 0:
            # 空仓 + 未参与：说清「上一笔今天平掉了」和「下一笔才计入」，
            # 否则用户会以为持仓记录丢了（旧版这里会写「上面的浮盈」，可空仓根本没有浮盈）
            _head = "空仓中 · 本轮无需操作"
            _body = ("%s你没有实际持仓，这笔盈亏<b>不计入账户</b> —— 邮件推演账户现值就是本金 "
                     "<b>%.0f USDT</b>。下一笔信号出现时推演按本金 %.0f USDT 起算滚仓；"
                     "<b>真实下单按币安账户实际权益 × 敞口</b>，与该推演本金无关。"
                     % (("上一笔（%s 开的%s）已在 %s 开盘平仓，"
                         % (_jc["entry_date"], sig_text(_jc["dir"]), _jc["exit_date"]))
                        if _jc else "当前空仓，",
                        pos["base"], pos["base"]))
        else:
            _head = "尚未开始参与 · 本轮无需操作"
            _body = ("当前这笔（%s 开的%s）你还没有实际持仓，<b>不计入账户</b> —— "
                     "邮件推演账户现值就是本金 <b>%.0f USDT</b>。信号翻转后推演按本金 %.0f USDT × 敞口起算；"
                     "<b>真实下单按币安账户实际权益 × 敞口</b>，与该推演本金无关。"
                     % (pos.get("entry_date") or "—", sig_text(pos["dir"]),
                        pos["base"], pos["base"]))
        banner = ('<div class="banner" style="background:#eef3f8;border-left:5px solid #2471a3;'
                  'border-radius:0 10px 10px 0;padding:13px 16px;margin-bottom:14px">'
                  '<div style="color:#1b4f72;font-size:15px;font-weight:700">%s</div>'
                  '<div style="color:#33607f;font-size:12.5px;margin-top:6px;line-height:1.65">'
                  '%s</div></div>' % (_head, _body))
    elif changes:
        detail = "；".join(changes)
        banner = ('<div class="banner" style="background:%s;border-radius:10px;padding:15px 16px;'
                  'margin-bottom:14px">'
                  '<div style="color:#fff;font-size:17px;font-weight:800;letter-spacing:.3px">'
                  '【仓位变更提醒】请及时操作</div>'
                  '<div style="color:#ffe6e2;font-size:13px;margin-top:7px;line-height:1.65">%s</div></div>'
                  % (C_UP, detail))
    else:
        hold = "%s %s" % (pos["tag"], sig_text(pos["dir"]))
        banner = ('<div class="banner" style="background:#eef7f0;border-left:5px solid %s;'
                  'border-radius:0 10px 10px 0;padding:13px 16px;margin-bottom:14px">'
                  '<div style="color:#14532d;font-size:15px;font-weight:700">仓位不变，无需操作</div>'
                  '<div style="color:#3d6b4f;font-size:12.5px;margin-top:6px;line-height:1.65">%s</div></div>'
                  % (C_DOWN, hold))

    # ---------- 持仓明细卡 ----------
    def detail_card(p, label, extra):
        if p["dir"] == 0:
            return ('<div style="background:#fff;border-radius:12px;padding:14px 16px;margin-top:12px">'
                    '<div style="font-size:14px;font-weight:700;color:#1c2833;margin-bottom:9px">%s</div>'
                    '<table role="presentation" style="width:100%%;border-collapse:collapse;font-size:13.5px">'
                    '<tr><td style="padding:4px 0;color:%s;width:46%%">%s</td>'
                    '<td style="padding:4px 0">%.0f USDT（空仓中，全额在手）</td></tr>'
                    '<tr><td style="padding:4px 0;color:%s">账户现值<span style="font-size:11.5px">（起算 + 滚仓）</span></td>'
                    '<td style="padding:4px 0;font-weight:700">%.2f USDT（%.2f 倍）'
                    '<div style="font-size:11px;font-weight:400;color:#8a9aab;margin-top:3px">%s</div></td></tr>'
                    '<tr><td style="padding:4px 0;color:%s">↳ 回测全程参考</td>'
                    '<td style="padding:4px 0;color:#8a9aab;font-size:12.5px">'
                    '滚仓 %.0f USDT（%.1f 倍）· 固定本金 %.0f USDT（%.1f 倍）</td></tr>'
                    '%s</table></div>'
                    % (label, C_MUTED, ("账户权益" if p.get("part_n") else "本金"),
                       p.get("acc") or p["base"], C_MUTED,
                       p["now_equity"], p["now_mult"],
                       ("本金 %s + 已实现 %s（参与后 %d 笔）"
                        % (format(p["base"], ",.0f"),
                           format(p["realized_since"], "+,.2f"), p["part_n"]))
                       if p.get("part_n") else "",
                       C_MUTED, p["comp_equity"], p["comp_mult"],
                       p["equity"], p["equity"] / p["base"] if p["base"] else 0.0,
                       extra))
        c = sig_color(p["dir"])
        # 双向止损价单独一行：这是下单时要照着挂条件单的价格，必须显眼
        stop_row = ""
        if p.get("stop_px"):
            # 如果已按实盘成本价重算过（加仓后加权），标出来 —— 否则你对照币安看到的
            # 成本价和邮件里的「成本价」不一致，会以为算错了
            _real = p.get("entry_px_real")
            _sub = ("　按实盘成本价 %.2f 计算" % _real) if _real else ""
            _is_long = p["dir"] > 0
            stop_row = ('<tr><td style="padding:4px 0;color:%s">止损价'
                        '<span style="font-size:11.5px">（%s）</span>%s</td>'
                        '<td style="padding:4px 0;font-weight:700;color:%s">%.2f USDT'
                        '<span style="font-weight:400;color:#8a9aab;font-size:12px">'
                        '　距现价 %+.2f%%</span></td></tr>'
                        % (C_MUTED, "跌到此价市价卖出" if _is_long else "涨到此价市价买回",
                           _sub, C_UP if not _is_long else C_DOWN,
                           p["stop_px"], p["stop_pct"] * 100.0))
        # 「本金 + 浮盈」那一行的小字：未参与时浮盈不计入，措辞要跟着变
        if p.get("pending"):
            eq_sub = "本金 %s（这笔未参与，浮盈不计入）" % format(p["base"], ",.0f")
        elif p.get("part_n"):
            eq_sub = "本金 %s + 已实现 %s（参与后 %d 笔）+ 浮盈 %s" % (
                format(p["base"], ",.0f"), format(p["realized_since"], "+,.2f"),
                p["part_n"], money(p["upnl"]))
        else:
            eq_sub = "本金 %s + 浮盈 %s" % (format(p["base"], ",.0f"), money(p["upnl"]))
        return ('<div style="background:#fff;border-radius:12px;padding:14px 16px;margin-top:12px">'
                '<div style="font-size:14px;font-weight:700;color:#1c2833;margin-bottom:9px">'
                '%s <span style="font-weight:400;color:%s;font-size:12.5px">· %s</span></div>'
                '<table role="presentation" style="width:100%%;border-collapse:collapse;font-size:13.5px">'
                '<tr><td style="padding:4px 0;color:%s;width:46%%">成本价（入场价）</td>'
                '<td style="padding:4px 0;font-weight:700">%.2f USDT</td></tr>'
                '%s'
                '<tr><td style="padding:4px 0;color:%s">最新收盘价</td>'
                '<td style="padding:4px 0">%.2f USDT</td></tr>'
                '<tr><td style="padding:4px 0;color:%s">推演持仓数量</td>'
                '<td style="padding:4px 0">%.6f %s'
                '<span style="font-weight:400;color:#8a9aab;font-size:11.5px">'
                '　模拟滚仓口径，真实数量见「真实账户」卡</span></td></tr>'
                '<tr><td style="padding:4px 0;color:%s">推演入场名义（模拟权益×敞口）</td>'
                '<td style="padding:4px 0">%.2f USDT（%.0f × %.2f× 仓位比例）</td></tr>'
                '<tr><td style="padding:4px 0;color:%s">当前市值</td>'
                '<td style="padding:4px 0">%.2f USDT</td></tr>'
                '<tr><td style="padding:4px 0;color:%s">浮动盈亏</td>'
                '<td style="padding:4px 0">%s USDT（%s）</td></tr>'
                '<tr><td style="padding:4px 0;color:%s">已持有</td>'
                '<td style="padding:4px 0">%d 天（自 %s）</td></tr>'
                '<tr><td style="padding:4px 0;color:%s">账户现值<span style="font-size:11.5px">（起算 + 滚仓）</span></td>'
                '<td style="padding:4px 0;font-weight:700">%.2f USDT（%.2f 倍）'
                '<div style="font-size:11px;font-weight:400;color:#8a9aab;margin-top:3px;line-height:1.5">'
                '%s</div></td></tr>'
                '<tr><td style="padding:4px 0;color:%s">↳ 回测全程参考</td>'
                '<td style="padding:4px 0;color:#8a9aab;font-size:12.5px">'
                '滚仓 %.0f USDT（%.1f 倍）· 固定本金 %.0f USDT（%.1f 倍）</td></tr>'
                '%s</table></div>'
                % (label, c, p["leg"], C_MUTED, p["entry_px"], stop_row, C_MUTED, p["cur_px"], C_MUTED,
                   p["qty"], sym.replace("USDT", ""), C_MUTED,
                   p["notional"], p.get("acc") or p["base"], p["expo"], C_MUTED, p["mkt_value"], C_MUTED,
                   _money_cell(p["upnl"]), _pct_cell(p["upnl_pct"]), C_MUTED,
                   p["hold_days"], p["entry_date"], C_MUTED,
                   p["now_equity"], p["now_mult"],
                   eq_sub,
                   C_MUTED, p["comp_equity"], p["comp_mult"],
                   p["equity"], p["equity"] / p["base"] if p["base"] else 0.0,
                   extra))

    extra = ""
    if pos.get("pending"):
        _sub = ("当前空仓，没有持仓可算；邮件推演账户现值 = 本金 %.0f USDT，下一笔信号起计入滚仓"
                "（真实下单仍按币安实际权益 × 敞口）"
                % pos["base"] if pos["dir"] == 0 else
                "这笔你没有实际持仓，上面的浮盈只是信号推演，不计入账户；从下一笔开始计入")
        extra += ('<tr><td style="padding:4px 0;color:%s">参与状态</td>'
                  '<td style="padding:4px 0;color:#1b4f72"><b>%s</b>'
                  '<div style="font-size:11px;font-weight:400;color:#8a9aab;margin-top:3px;line-height:1.5">'
                  '%s</div></td></tr>'
                  % (C_MUTED, "空仓 · 尚未参与" if pos["dir"] == 0 else "尚未参与", _sub))
    if pos["dir"] != 0 and res.get("short_risk"):
        r = res["short_risk"]
        _epx = pos.get("entry_px") or r["entry_px"]
        _mv = abs(r["liq_px"] / _epx - 1) * 100 if _epx else 0.0
        # 用 += 而不是 =，否则「参与状态」那行会被覆盖掉（空头 + 未参与时会丢）
        _dir_cn = "下跌" if r.get("kind") == "long" else "上涨"
        # 当前持仓的**建仓名义倍数**决定全仓强平线（resize_on_drift=false 持仓期间名义固定），
        # 不是当日目标敞口 expo_now，也不是 cap 上限；逐仓模式不显示全仓口径
        _cross_txt = liq_dual_txt(cfg, pos.get("expo") or pos.get("expo_now"), _dir_cn)
        extra += ('<tr><td style="padding:4px 0;color:%s">爆仓价 / 安全余量</td>'
                  '<td style="padding:4px 0">%.2f USDT / <b>%.2f pp</b>'
                  '<div style="font-size:11px;font-weight:400;color:#8a9aab;margin-top:3px;line-height:1.5">'
                  '价格%s %.1f%% 触逐仓保守线（%d× %s）%s</div></td></tr>'
                  % (C_MUTED, r["liq_px"], r["margin"] * 100,
                     _dir_cn, _mv, int(r["lev"]), E.MARGIN_CN,
                     ("；" + _cross_txt) if _cross_txt else ""))
    if pos["dir"] != 0 and pos.get("margin"):
        _acc_ref = pos.get("acc") or pos["base"] or 0.0
        extra += ('<tr><td style="padding:4px 0;color:%s">占用保证金</td>'
                  '<td style="padding:4px 0">%.2f USDT（%.0f%% 权益 · %d× %s）</td></tr>'
                  % (C_MUTED, pos["margin"],
                     (pos["margin"] / _acc_ref * 100) if _acc_ref else 0.0,
                     int(pos.get("leverage", 1)), E.MARGIN_CN))

    # ---------- 最近平仓 ----------
    def recent_table(p, title):
        rec = p["recent"][-3:]
        if not rec:
            return ""
        rows = ""
        for t in rec:
            # 「刚平仓」那笔是今天开盘才成交的，标一下，免得看着像凭空多出来一笔
            mark = ('<span style="color:#1b4f72;font-size:10.5px;font-weight:700;'
                    'background:#eaf1f8;border-radius:3px;padding:1px 4px;margin-left:4px">'
                    '今日平仓</span>' if t.get("just_closed") else "")
            # 止损出场的也标出来 —— 和信号反转离场不是一回事，看回测时要能区分
            if t.get("why") == "stop":
                mark += ('<span style="color:#8a4b00;font-size:10.5px;font-weight:700;'
                         'background:#fdf0e3;border-radius:3px;padding:1px 4px;margin-left:4px">'
                         '止损</span>')
            # 你参与之后平掉的：金额就是实际滚仓盈亏，直接当主数字，打「已计入」标。
            # 参与之前的：只是回测历史，按每笔 base 固定本金折算，滚仓口径另起一行小字。
            _my = t.get("my_pnl")
            if _my is not None:
                _amt = _my
                _sub2 = ""
                mark += ('<span style="color:#1e6b3a;font-size:10.5px;font-weight:700;'
                         'background:#e6f4ec;border-radius:3px;padding:1px 4px;margin-left:4px">'
                         '已计入</span>')
            else:
                _amt = t["pnl"]
                _c = t.get("comp_pnl", 0.0)
                _sub2 = ""
                # 「若从 2017 年一路滚过来这笔会是多少」只在还没参与时给 ——
                # 一旦有了自己的实盘记录，这行就是噪音，删掉免得和「已计入」混在一起。
                if not p.get("part_n") and abs(_c - t["pnl"]) > max(abs(t["pnl"]) * 0.05, 1.0):
                    _sub2 = ('<div style="color:#8a9aab;font-size:10.5px;font-weight:400;'
                             'margin-top:2px">滚仓 %s%s</div>'
                             % ('+' if _c > 0 else '', format(_c, ",.0f")))
            rows += ('<tr><td style="padding:8px 4px;border-bottom:1px solid #eef1f5;font-size:12.5px">'
                     '%s → %s%s<div style="color:#8a9aab;font-size:11.5px">%.2f → %.2f</div></td>'
                     '<td style="padding:8px 4px;border-bottom:1px solid #eef1f5;font-size:12.5px;'
                     'text-align:center;color:%s">%s</td>'
                     '<td style="padding:8px 4px;border-bottom:1px solid #eef1f5;font-size:12.5px;'
                     'text-align:right;white-space:nowrap">%s%s</td></tr>'
                     % (t["entry_date"], t["exit_date"], mark, t["entry_px"], t["exit_px"],
                        sig_color(t["dir"]), sig_text(t["dir"]), _money_cell(_amt), _sub2))
        _tail = ("标「今日平仓」的是今天开盘刚平掉的那笔 · "
                 if any(t.get("just_closed") for t in rec) else "")
        if p.get("part_n"):
            _sub = ("（%s标<b>「已计入」</b>的是你参与后平掉的，金额为<b>从 %s U 起逐笔滚仓</b>的"
                    "实际盈亏，已累加进上方账户现值；其余是参与前的回测历史，"
                    "按<b>每笔 %s U</b> 折算，只作参考）"
                    % (_tail, format(p["base"], ",.0f"), format(p["base"], ",.0f")))
        else:
            _csum = sum(t.get("comp_pnl", 0.0) for t in rec)
            _sub = ("（回测历史，不计入上方账户 · %s金额按<b>每笔 %s U 本金</b>折算；"
                    "若按滚仓口径，这 %d 笔合计 %s U）"
                    % (_tail, format(p["base"], ",.0f"), len(rec), format(_csum, ",.0f")))
        return ('<div style="background:#fff;border-radius:12px;padding:14px 16px;margin-top:12px">'
                '<div style="font-size:14px;font-weight:700;color:#1c2833;margin-bottom:8px">%s'
                '<span style="font-weight:400;font-size:12px;color:#8a9aab">%s</span></div>'
                '<table role="presentation" style="width:100%%;border-collapse:collapse;'
                'table-layout:fixed">'
                '<colgroup><col style="width:48%%"><col style="width:18%%"><col style="width:34%%"></colgroup>'
                '<tr><th style="padding:6px 4px;text-align:left;font-size:12px;color:%s">持仓期 / 成本→出场</th>'
                '<th style="padding:6px 4px;text-align:center;font-size:12px;color:%s">方向</th>'
                '<th style="padding:6px 4px;text-align:right;font-size:12px;color:%s">盈亏(U)</th></tr>'
                '%s</table></div>'
                % (title, _sub, C_MUTED, C_MUTED, C_MUTED, rows))

    recent = recent_table(pos, "最近 3 笔已平仓")

    # ---------- 下单计划 ----------
    orders_html = ""
    # ⚠ 即使 orders 为空也要渲染 notes：T.preview 抛异常（读账户失败）时
    #   actions=[] 而 notes 里带着失败原因，只看 orders 会把原因整块吞掉。
    if res["orders"] or res["notes"]:
        li = "".join('<li style="margin:5px 0">%s</li>' % a for a in res["orders"])
        note = "".join('<div style="color:#8a9aab;font-size:12.5px;margin-top:4px">%s</div>' % n
                       for n in res["notes"])
        mode = ("<b style='color:%s'>真实下单已开启</b>" % C_UP if res["live_enabled"]
                else "<b>演练模式（不会真实下单）</b>")
        orders_html = ('<div style="background:#fff;border-radius:12px;padding:14px 16px;margin-top:12px;'
                       'font-size:13.5px;color:#3d566e">'
                       '<div style="font-size:14px;font-weight:700;color:#1c2833;margin-bottom:8px">'
                       '执行计划</div>%s<ul style="margin:8px 0 8px 18px;padding:0">%s</ul>%s</div>'
                       % (mode, li, note))

    warn = ""
    if res["warnings"]:
        warn = ('<div style="background:#fef9f0;border-left:4px solid #d68910;padding:11px 15px;'
                'border-radius:0 8px 8px 0;font-size:13px;color:#7a5410;margin-top:12px">'
                + "<br>".join(res["warnings"]) + "</div>")

    # ---------- 4 年周期 · 加U日历（第51轮新增，strategy.cycle_calendar 可关） ----------
    # 常驻卡片：当前所处周期窗口 + 未来 4 年窗口表 + 加U建议。只做资金安排参考，
    # 不改任何信号；切窗当天的橙色提醒走 warnings（见 main）。
    cycle_html = ""
    if strict_bool(cfg["strategy"].get("cycle_calendar"), "strategy.cycle_calendar", default=True):
        try:
            _now_ms = int(time.time() * 1000)
            _cur, _nxt, _rows, _nh = _cycle_windows(_now_ms)
            if _cur:
                _cur_tag = ('<b style="color:#1e8449">💰 本窗口建议提前加U</b>' if _cur["fund"]
                            else '<b style="color:#b03a2e">⛔ 本窗口不建议加U追高</b>')
                _head = ('距下次减半（预计 %s，按区块均值外推 ±3 个月）还有 <b>%d 天</b> · '
                         '当前【%s】剩余 <b>%d 天</b> · %s'
                         % (E.fdate(_nh),
                            max(0, int(round((_nh - _now_ms) / float(E.DAY_MS)))) if _nh else 0,
                            _cur["name"],
                            max(0, int(round((_cur["end"] - _now_ms) / float(E.DAY_MS)))),
                            _cur_tag))
                _trs = []
                for s, e, nm, short, fund in _rows:
                    _is_cur = s <= _now_ms < e
                    _days = ('进行中 · 剩 %d 天' % max(0, int(round((e - _now_ms) / float(E.DAY_MS))))
                             if _is_cur else
                             '还有 %d 天' % max(0, int(round((s - _now_ms) / float(E.DAY_MS)))))
                    _trs.append(
                        '<tr style="background:%s"><td style="padding:7px 4px;white-space:nowrap;'
                        'font-weight:%s">%s</td>'
                        '<td style="padding:7px 4px;white-space:nowrap">%s ~ %s</td>'
                        '<td style="padding:7px 4px;white-space:nowrap">%s</td>'
                        '<td style="padding:7px 4px">%s%s</td></tr>'
                        % ('#eafaf1' if _is_cur else ('transparent' if fund else '#fbfcfd'),
                           '700' if _is_cur else '400', nm,
                           E.fdate(s), E.fdate(e), _days,
                           '💰 ' if fund else '⛔ ', short))
                cycle_html = (
                    '<div style="background:#fff;border-radius:12px;padding:14px 16px;margin-top:12px;'
                    'font-size:13.5px;color:#3d566e">'
                    '<div style="font-size:14px;font-weight:700;color:#1c2833;margin-bottom:8px">'
                    '📅 4 年减半周期 · 加U日历</div>'
                    '<div style="font-size:12.5px;color:#8a9aab;line-height:1.7">%s</div>'
                    '<div style="font-size:13px;margin-top:8px;line-height:1.7">%s</div>'
                    '<table class="tbl" role="presentation" style="margin-top:10px">'
                    '<colgroup><col style="width:17%%"><col style="width:31%%">'
                    '<col style="width:19%%"><col style="width:33%%"></colgroup>'
                    '<tr><th style="text-align:left">窗口</th><th style="text-align:left">区间</th>'
                    '<th style="text-align:left">倒计时</th><th style="text-align:left">动作</th></tr>'
                    '%s</table>'
                    '<div style="color:#8a9aab;font-size:11.5px;margin-top:9px;line-height:1.65">'
                    '窗口划分依据历史 3 个完整周期统计（2012/2016/2020 年减半：大底在减半前约 17 个月、'
                    '顶部集中在减半后 11–18 个月、顶后约 12 个月大跌）。「💰」= 建议提前把 U 加进账户的窗口，'
                    '「⛔」= 不加U追高。周期可能拉长或缩短——这是资金安排参考，不是行情预测，不构成投资建议。</div>'
                    '</div>'
                    % (_head, _cur["advice"], "".join(_trs)))
        except Exception as _cye:
            cycle_html = ('<div style="color:#8a9aab;font-size:11.5px;margin-top:12px">'
                          '周期日历渲染失败（不影响其他内容）：%s</div>' % str(_cye)[:120])

    # 账户现值的算式 + 这一笔的仓位算式（滚仓口径：名义 = 当时账户权益 × 敞口）
    _acc = pos.get("acc") or pos["base"]
    if pos.get("part_n"):
        _eq_formula = ("本金 %s + 已实现 %s（参与后已平 %d 笔）+ 当前浮盈 = 账户现值"
                       % (format(pos["base"], ",.0f"),
                          format(pos["realized_since"], "+,.0f"), pos["part_n"]))
    else:
        _eq_formula = "本金 %s + 当前浮盈 = 账户现值" % format(pos["base"], ",.0f")
    if pos["dir"] == 0:
        _pos_rule = ("下一笔进场时：名义 = 届时账户权益 <b>%s U</b> × 届时敞口"
                     "（按现在算约 %.2f×，上限 %.2f×）"
                     % (format(_acc, ",.0f"), pos.get("ref_expo") or 0.0,
                        float(cfg["strategy"].get("exposure_cap", 1.0))))
    elif pos.get("part_n"):
        _pos_rule = ("这一笔的仓位：名义 = 当时账户权益 <b>%s U</b> × 敞口 %.2f× = "
                     "<b>%s USDT</b>（数量 %.6f BTC）—— 赚了下一笔自动变大，这就是滚仓"
                     % (format(_acc, ",.0f"), pos["expo"] or 0.0,
                        format(pos["notional"], ",.2f"), pos["qty"]))
    else:
        _pos_rule = ("这一笔的仓位：名义 = 本金 <b>%s U</b> × 敞口 %.2f× = "
                     "<b>%s USDT</b>（数量 %.6f BTC）"
                     % (format(pos["base"], ",.0f"), pos["expo"] or 0.0,
                        format(pos["notional"], ",.2f"), pos["qty"]))

    return """<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{margin:0;background:#f2f4f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;-webkit-text-size-adjust:100%%}
.card{background:#fff;border-radius:12px;padding:15px 16px;margin-top:12px}
table{width:100%%;border-collapse:collapse;table-layout:fixed}
.banner{word-break:break-word;overflow-wrap:anywhere}
.tbl th{background:#eef3f8;padding:9px 4px;font-size:12px;color:#34495e;font-weight:700;white-space:nowrap}
.tbl td{font-size:13px}
@media only screen and (max-width:480px){
  .wrap{padding:12px 10px 30px !important}
  .card{padding:13px 11px !important}
  .tbl th{font-size:11px !important;padding:8px 2px !important}
  .tbl td{font-size:12px !important;padding:9px 2px !important}
}
</style></head>
<body>
<div class="wrap" style="max-width:680px;margin:0 auto;padding:20px 14px 40px">

%(banner)s
%(env_banner)s

<div style="background:#fff;border-radius:12px;padding:16px 18px">
  <div style="font-size:18px;font-weight:800;color:#1c2833">BTC 日线趋势策略 · 每日检测</div>
  <div style="color:%(muted)s;font-size:12.5px;margin-top:6px;line-height:1.6">
    标的 %(sym)s · 数据截至 <b>%(bar)s</b> 收盘（%(close).2f USDT）<br>
    <b>本金 %(base).0f USDT 起</b>（之后按权益滚仓，参与前的回测盈亏不计入）· 当前 <b>%(now_mult).2f 倍</b><br>
    %(rule)s · 生成时间 %(gen)s · 代码版本 %(ver)s</div>
</div>

<div class="card">
  <div style="font-size:14px;font-weight:700;color:#1c2833;margin-bottom:10px">当前持仓</div>
  <table class="tbl" role="presentation">
    <colgroup><col style="width:21%%"><col style="width:13%%"><col style="width:22%%">
      <col style="width:22%%"><col style="width:22%%"></colgroup>
    <tr><th style="text-align:left">策略</th><th style="text-align:center">持仓</th>
        <th style="text-align:right">成本价</th><th style="text-align:right">现价</th>
        <th style="text-align:right">浮动盈亏</th></tr>
    %(row)s
  </table>
  <div style="color:#8a9aab;font-size:11.5px;margin-top:9px;line-height:1.65">
    成本价 = 信号翻转后次日开盘成交价（含滑点）；名义 = 届时账户权益 × 敞口比例；
    收益率 = 浮盈 ÷ 入场名义。盈亏均已扣手续费 / 资金费。金额单位 USDT。
  </div>
</div>

%(real_card)s

%(detail)s
%(recent)s
%(orders)s
%(warn)s
%(cycle)s

<div style="color:#8a9aab;font-size:11.5px;margin-top:20px;line-height:1.75">
  <b>关于「账户现值」（以下是回测推演，非真实账户）：</b><br>
  本节的数字（本金、现值、倍数、回测终值）都是<b>策略回测推演</b>，只用来说明「假设一直跟着做」的理论表现，
  <b>不是你币安账户里的真实资金</b>；你的真实余额和真实成交记录见上方「真实账户」卡片。<br>
  · <b>本邮件采用「从现在起算 + 滚仓」</b>：本金就是 <b>%(base).0f USDT</b>，
  %(_eq_formula)s，当前 <b>%(now).2f USDT（%(now_mult).2f 倍）</b>。
  参与之前的历史回测盈亏<b>不计入</b>这个数字 —— 那是回测数据，不是你的实盘。<br>
  · %(_pos_rule)s。<br>
  %(pending_note)s
  · <b>真实下单口径（重要）</b>：定时任务自动下单、平仓、补挂止损时，下单数量一律按<b>币安账户实际权益 × 当时敞口</b>计算
  （实际权益 = 现货 USDT + 现货 BTC 市值 + 合约钱包余额 + 合约未实现盈亏），
  <b>与上面推演的 %(base).0f USDT 本金无关</b>；上面「按本金进场」说的都是邮件推演账户，不是真实下单金额。<br>
  · <b>「回测全程参考」</b>（仅供了解这套策略长期跑下来什么水平）：
  若从 %(first_month)s 就用 %(base).0f U 一路跟着做 ——
  <b>固定本金</b>（每笔都按 %(base).0f U 开仓）终值 %(fix).0f USDT（%(fix_mult).1f 倍）；
  <b>滚仓</b>（每笔按当时账户权益开仓、利润滚入下一笔）终值 %(cmp).0f USDT（%(cmp_mult).1f 倍）。
  两者收益率完全相同，滚仓只是把绝对金额放大了 %(mult_ratio).1f 倍。<br>
  · <b>滚仓怎么执行</b>：每笔都按「当时账户权益 × 敞口 %(_expo_ref).2f×」下单，
  赚了下一笔自动变大、亏了自动缩小。收益高，但回撤与亏损期的缩水也同步放大，
  中途要能扛住 %(mdd_txt)s 回撤才拿得住。<br><br>
  仓位规则：名义 = 权益 × 敞口；敞口 = min(上限 %(expocap).2f×, 波动率目标 %(vt_pct).1f%% ÷ 当日波动率)，每天随波动率浮动（不是固定满仓）。<br>
  %(regime_txt)s。<br>
  <b>止损规则</b>：%(stop_txt)s。<br>
  历史参考：%(first_month)s 至今（%(span_years).2f 年）胜率 %(win_rate).0f%%，盈亏比 %(pl_ratio).1f，最大回撤 %(mdd_txt)s，最长水下 %(uw_txt)s。<br>
  双腿均按合约 %(lev)g× %(margin_cn)s 杠杆——杠杆只决定保证金占用与逐仓保守爆仓线，不决定仓位大小（仓位 = 权益 × 敞口，见上）；价格逆行 %(liqline).1f%% 触逐仓保守线；%(cross_note)s空头历史最深逆行 %(adv_txt)s。<br>
  <b>本邮件是回测规则的机械信号，不构成投资建议。</b>加密资产波动极大，请自行判断并控制风险。
</div>

</div></body></html>""" % {
        # 周期日历卡（第51轮）：空串 = 开关关闭或渲染失败，不占版面。
        "cycle": cycle_html,
        # 环境横幅：主网/测试网必须一眼分清，否则切到实盘后邮件措辞和演练一模一样，
        # 用户分不清刚才那笔是虚拟币还是真金白银（上主网前的真实风险）。
        # 用 strict_bool，和 Binance 客户端的环境判定完全一致（避免 "false" 字符串误判）。
        "env_banner": (
            ('<div style="background:#fff1f0;border:2px solid #e74c3c;border-radius:10px;'
             'padding:12px 16px;margin-bottom:12px;font-size:14px;font-weight:700;color:#c0392b">'
             '⚠ 实盘主网（MAINNET）· 真金白银 — 本邮件涉及真实资金，请仔细核对</div>')
            if not strict_bool((cfg.get("binance") or {}).get("use_testnet", True),
                               "binance.use_testnet", default=True) else
            ('<div style="background:#f4f6f8;border-radius:8px;padding:8px 14px;'
             'margin-bottom:12px;font-size:12px;color:#7f8c8d">'
             '测试网（TESTNET）· 虚拟资金，不涉及真实资产</div>')),
        "banner": banner, "muted": C_MUTED, "sym": sym,
        "bar": res["bar_date"], "close": res["close"], "gen": fdt(),
        # 代码版本 = 本文件的最后修改时间：换机器/换副本后一眼能看出
        # 这封邮件是哪个版本生成的（多台机器跑同一策略时分不清就会扯皮）
        "ver": _code_version(),
        "pending_note": (
            ("<b>⚠ 当前这笔你还没有参与</b>（%s 开的%s），所以它的浮盈<b>不计入</b>邮件推演账户现值，"
             "推演账户就是本金 <b>%.0f USDT</b>；信号翻转后推演按本金起算滚仓，"
             "<b>真实下单仍按币安账户实际权益 × 敞口</b>。<br>"
             % (pos.get("entry_date") or "—", sig_text(pos["dir"]), pos["base"]))
            if (pending and pos["dir"]) else
            ("<b>⚠ 你还没有参与</b>：当前空仓，推演账户就是本金 <b>%.0f USDT</b>；"
             "下一笔信号出现时推演按本金起算滚仓，"
             "<b>真实下单仍按币安账户实际权益 × 敞口</b>。<br>"
             % pos["base"])
            if pending else ""),
        "base": pos["base"],
        "first_month": fdate(res["bars"][0]["t"])[:7],
        "span_years": max(
            (res["bars"][-1]["t"] - res["bars"][0]["t"]) / (365.25 * 86400000.0), 0.0),
        "now": pos["now_equity"],
        "now_mult": pos["now_mult"],
        "notional": pos["notional"],
        "_eq_formula": _eq_formula,
        "_pos_rule": _pos_rule,
        "fix": pos["equity"],
        "fix_mult": (pos["equity"] / pos["base"]) if pos["base"] else 0.0,
        "cmp": pos["comp_equity"],
        "cmp_mult": pos["comp_mult"],
        "mult_ratio": (pos["comp_equity"] / pos["equity"]) if pos["equity"] else 0.0,
        "expo": pos["expo"],
        "_expo_ref": (pos["expo"] or pos.get("ref_expo") or 0.0),
        "expocap": cfg["strategy"]["exposure_cap"],
        "vt_pct": float(cfg["strategy"]["vt"]) * 100.0,
        "lev": float(cfg["binance"]["leverage"]),
        "margin_cn": E.MARGIN_CN,
        "liqline": 100.0 / float(cfg["binance"]["leverage"]),
        "cross_note": (("CROSSED 全仓实际约 %.1f%%（满仓名义上限下，全仓由名义倍数决定）；"
                        % (crossed_liq_pct(cfg) * 100.0)) if is_crossed(cfg) else ""),
        "regime_txt": regime_txt,
        "stop_txt": stop_txt,
        "rule": (("多头合约 %g× %s杠杆 · 空头合约 %g× %s杠杆 · 仓位=权益×敞口（波动率目标，上限 %.2f×）· %s"
                  % (float(cfg["binance"]["leverage"]), E.MARGIN_CN,
                     float(cfg["binance"]["leverage"]), E.MARGIN_CN,
                     float(cfg["strategy"]["exposure_cap"]), regime_txt))
                 if E.LONG_ON_FUT else
                 ("多头走现货 · 空头走合约 %g× %s杠杆 · 仓位=权益×敞口（上限 %.2f×）· %s"
                  % (float(cfg["binance"]["leverage"]), E.MARGIN_CN,
                     float(cfg["strategy"]["exposure_cap"]), regime_txt))),
        "closed_n": pos["closed_n"],
        "win_rate": pos["win_rate"] * 100.0,
        "pl_ratio": pos["pl_ratio"],
        "mdd_txt": "%.1f%%" % (pos["mdd"] * 100),
        "uw_txt": "%d 天" % pos["uw"],
        "adv_txt": "%.1f%%" % (pos["adverse"] * 100),
        "row": pos_row(pos, (("当前信号（空仓中·回测推演）" if pos["dir"] == 0 else "当前信号（未参与·回测推演）")
                             if pending else "当前策略")),
        "real_card": real_account_card(
            cfg, res.get("bnc"), res.get("ref_price") or cfg["strategy"].get("_price", 0.0),
            snap=res.get("acct_snap"), queried=res.get("acct_queried", False),
            cache=res.get("acct_cache")),
        "detail": detail_card(pos, "混合载体 · 双均线 %d/%d" % (_fast, _slow), extra),
        "orders": orders_html, "warn": warn,
        "recent": recent,
    }


def send_mail(cfg, subject, html):
    em = cfg["email"]
    # ⚠ 必须 strict_bool：配置写成字符串 "false" 时 bool("false")==True →
    #   想关邮件却照发 / 想关 SSL 却走明文 STARTTLS。
    if not strict_bool(em.get("enabled"), "email.enabled", default=False):
        return False, "邮件未启用（email.enabled = false）"
    # to 偶尔会被手改成一个字符串而不是列表：", ".join("a@b.com") 会拆成
    # "a, @, b, ., c, o, m"，收件人全是乱字符号。这里统一规整成列表。
    to = em["to"]
    if isinstance(to, str):
        to = [x.strip() for x in to.replace(";", ",").split(",") if x.strip()]
        em["to"] = to
    if not em["sender"] or not em["password"] or not to:
        return False, "邮件配置不完整（缺少 sender / password / to）"

    msg = MIMEText(html, "html", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    label = em.get("strategy_label") or "BTC动量策略 · SMA50过滤多头 1×做空"
    msg["From"] = formataddr((str(Header(label, "utf-8")), em["sender"]))
    msg["To"] = ", ".join(em["to"])
    msg["Date"] = formatdate(localtime=True)

    last_err = None
    for attempt in range(1, int(em["max_retries"]) + 1):
        delivered = False
        try:
            ctx = ssl.create_default_context()
            if strict_bool(em.get("use_ssl"), "email.use_ssl", default=True):
                # local_hostname 必须给：本机主机名含中文会让 EHLO 以 ascii 编码失败
                s = smtplib.SMTP_SSL(em["server"], int(em["port"]), timeout=25,
                                     local_hostname="localhost", context=ctx)
            else:
                s = smtplib.SMTP(em["server"], int(em["port"]), timeout=25,
                                 local_hostname="localhost")
                s.starttls(context=ctx)
            s.login(em["sender"], em["password"])
            # sendmail 返回「被拒收件人」字典：多收件人时部分被拒不抛异常。
            # 旧代码丢弃它 → 误报「已发送至全部」+ 写 last_mailed_bar → 被拒者永不补发。
            refused = s.sendmail(em["sender"], em["to"], msg.as_string())
            delivered = True
            try:
                s.quit()
            except Exception:
                # 信已经交出去了，收尾断开失败不能算失败，更不能触发重发
                pass
            if refused:
                ok_list = [x for x in em["to"] if x not in refused]
                bad_list = list(refused.keys())
                if not ok_list:
                    # 全部被拒 = 发送失败，让上层重试/告警，别写「已发」
                    last_err = "所有收件人被拒：%s" % ", ".join(bad_list)
                    log("  ✘ %s" % last_err)
                    continue
                return True, ("已发送至 %s；⚠ 被拒未送达：%s"
                              % (", ".join(ok_list), ", ".join(bad_list)))
            return True, "已发送至 " + ", ".join(em["to"])
        except Exception as e:
            if delivered:
                # sendmail 成功之后才出错（多半是服务器断连）→ 只补一句提示，绝不重发
                return True, "已发送至 " + ", ".join(em["to"]) + "（收尾断连，不影响收信）"
            last_err = "%s: %s" % (type(e).__name__, e)
            log("  邮件第 %d 次尝试失败：%s" % (attempt, last_err))
            if attempt < int(em["max_retries"]):
                time.sleep(3 * attempt)
    return False, "发送失败（已重试 %d 次）：%s" % (em["max_retries"], last_err)


def lock_dir():
    """本机公用的发信锁目录：同一台机器上所有策略副本都往这里写锁。"""
    # Windows 用 %LOCALAPPDATA%；Linux/macOS 用 ~（不能用 /tmp —— 会被系统定期清理，
    # 而且多用户机器上是共享的，锁会互相干扰）。
    base = (os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
            or os.path.expanduser("~") or tempfile.gettempdir())
    d = os.path.join(base, "BTC_Strategy")
    try:
        os.makedirs(d, exist_ok=True)
        return d
    except Exception:
        return tempfile.gettempdir()


def _takeover_stale(path, stale_sec):
    """
    安全接管僵尸锁：旧锁确实过期时才删，返回 True 表示可以重新抢锁。

    ⚠ 不能直接 os.remove + O_EXCL：两个进程同时判旧锁过期时，A 删完建了新锁，
      B 的 remove 又把 A 的新锁删掉 → 双方都以为抢到（并发下单 / 重复发信）。
      这里用「接管锁」文件串行化：只有成功创建 <path>.takeover 的进程才允许删旧锁，
      删前再确认一次旧锁确实仍过期（不是别人刚建的新锁）。
    """
    tk = path + ".takeover"
    try:
        fd = os.open(tk, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        # 接管锁自身也可能是僵尸（接管进程中途崩了）→ 超过 60 秒清掉，下次再试
        try:
            if time.time() - os.path.getmtime(tk) > 60:
                os.remove(tk)
        except Exception:
            pass
        return False
    except Exception:
        return False
    try:
        try:
            if time.time() - os.path.getmtime(path) > stale_sec:
                os.remove(path)
                return True
        except Exception:
            return False
        return False
    finally:
        try:
            os.remove(tk)
        except Exception:
            pass


def claim_mail_slot(bar_date):
    """抢同一根日线的发信权（原子创建锁文件）。

    返回 (True, 锁文件路径, "") 表示抢到了，可以发。
    返回 (False, 路径, 占用者说明) 表示本机已经有一份策略副本发过这封邮件 ——
    这是「同一台机器上两份文件夹 / 两个计划任务同时跑」造成重复邮件的兜底。
    """
    path = os.path.join(lock_dir(), "sent_%s.lock" % bar_date)
    payload = "%s | %s | pid=%d" % (fdt(), os.path.abspath(__file__), os.getpid())
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        # 锁可能是「僵尸」：上一次运行抢到锁后、发信前被强制结束（断电 / 任务被 Kill），
        # 锁文件就留在那儿，这根日线以后永远发不出去。正常发信几十秒就完事，
        # 所以超过 10 分钟还挂着的一律认定为僵尸，接管重发。
        try:
            age = time.time() - os.path.getmtime(path)
        except Exception:
            age = 0.0
        if age > MAIL_LOCK_STALE_SEC:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    owner = f.read().strip()
            except Exception:
                owner = "（锁文件无法读取）"
            log("  ⚠ 发信锁已存在 %.0f 分钟（疑似上次异常退出），接管重发" % (age / 60.0))
            log("    原占用者：%s" % owner)
            # 安全接管（见 _takeover_stale）：直接 remove 再 O_EXCL 有 TOCTOU，
            # 两个进程同时接管会互删新锁 → 双份邮件。
            if not _takeover_stale(path, MAIL_LOCK_STALE_SEC):
                return False, path, "%s（僵尸锁正在被另一进程接管）" % owner
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except Exception as e:
                return False, path, "%s（僵尸锁接管失败：%s）" % (owner, e)
        else:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    owner = f.read().strip()
            except Exception:
                owner = "（锁文件无法读取）"
            return False, path, owner
    except Exception:
        return True, None, ""          # 锁不可用时不阻断发信
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    # 顺手清掉 30 天前的旧锁，别让目录越堆越多
    try:
        cut = time.time() - 30 * 86400
        for fn in os.listdir(lock_dir()):
            fp = os.path.join(lock_dir(), fn)
            if fn.startswith("sent_") and os.path.getmtime(fp) < cut:
                os.remove(fp)
    except Exception:
        pass
    return True, path, ""


def release_mail_slot(path):
    """发信失败时把锁还回去，让下一次运行还能补发。"""
    if not path:
        return
    try:
        if not os.path.exists(path):
            return
        # 只删「自己创建的」锁：若本进程卡了超过僵尸超时、锁已被另一副本接管，
        # 无条件删会把别人的锁删掉 → 第三个进程进来 = 同日线三封重复邮件。
        # 这和 btc_trade.release_lock() 的 owner 校验是对称的。
        with open(path, encoding="utf-8") as f:
            content = f.read()
        if ("pid=%d" % os.getpid()) not in content:
            return
        os.remove(path)
    except Exception:
        pass


def _ps(script):
    """跑一段 PowerShell，按 UTF-8 取回输出（避免中文乱码）。"""
    if sys.platform != "win32":
        # Linux / macOS 上没有 powershell：直接返回空，让 doctor 走「没找到」分支，
        # 而不是抛 FileNotFoundError 把整个诊断打断。
        return ""
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
           "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=300)
        return p.stdout.decode("utf-8", "replace")
    except Exception as e:
        return "[PowerShell 调用失败] %s: %s" % (type(e).__name__, e)


def doctor():
    """诊断「一次运行却收到两封邮件」：查计划任务、查策略副本、查发信锁。"""
    log("=" * 100)
    log(" 重复邮件诊断")
    log(" 时间：%s" % fdt())
    log(" 机器：%s    用户：%s" % (os.environ.get("COMPUTERNAME", "?"),
                                   os.environ.get("USERNAME", "?")))
    log(" 本目录：%s" % HERE)
    log("=" * 100)

    cfg = load_config()
    em = cfg["email"]
    st = cfg["strategy"]
    log("")
    log("【0】当前配置")
    log("      收件人：%s" % ", ".join(em["to"]))
    log("      always_mail=%s · mail_only_on_change=%s · 重试次数=%s"
        % (st.get("always_mail"), st.get("mail_only_on_change"), em.get("max_retries")))

    # ---------------------------------------------------------------- 计划任务
    log("")
    log("【1】本机计划任务（只看跑本策略的）")
    out = _ps(
        "$rows=@();"
        "Get-ScheduledTask | ForEach-Object {"
        "  $t=$_; $a=@(); foreach($x in $t.Actions){ $a += ($x.Execute + ' ' + $x.Arguments) };"
        "  $line=($a -join ' | ');"
        "  if($line -match '(?i)btc|silent'){"
        "    $i=Get-ScheduledTaskInfo -TaskName $t.TaskName -TaskPath $t.TaskPath;"
        "    $rows += ('  * {0}{1}   状态={2}   上次运行={3}   返回码=0x{4:X}' -f $t.TaskPath,$t.TaskName,$t.State,$i.LastRunTime,$i.LastTaskResult);"
        "    $rows += ('      命令：' + $line)"
        "  }"
        "};"
        "if($rows.Count -eq 0){'  （没找到相关计划任务）'} else {$rows}"
    )
    for line in out.splitlines():
        log(line)
    n_task = sum(1 for ln in out.splitlines() if ln.strip().startswith("* "))

    # ---------------------------------------------------------------- 策略副本
    log("")
    log("【2】本机上的策略副本（找 btc_monitor.py）")
    out2 = _ps(
        "$roots=@($env:USERPROFILE,'D:\\','E:\\');"
        "foreach($r in $roots){ if(Test-Path $r){"
        "  Get-ChildItem -LiteralPath $r -Filter 'btc_monitor.py' -Recurse -File -Depth 8 -ErrorAction SilentlyContinue | ForEach-Object {"
        "    $d=$_.DirectoryName; $lg=Join-Path $d 'monitor_log.txt'; $last='(无日志)';"
        "    if(Test-Path $lg){"
        "      $m=Select-String -LiteralPath $lg -Pattern '20\\d\\d-\\d\\d-\\d\\d \\d\\d:\\d\\d:\\d\\d' -AllMatches -ErrorAction SilentlyContinue | Select-Object -Last 1;"
        "      if($m){$last=$m.Matches[0].Value}"
        "    };"
        "    '  * ' + $d + '    最近一次运行=' + $last"
        "  }"
        "}}"
    )
    copies = []
    for line in out2.splitlines():
        if line.strip().startswith("* "):
            copies.append(line)
            log(line)
    if not copies:
        log("  （在用户目录下没找到其他副本；本目录之外的路径请手动确认）")
    n_copy = len(copies)

    # ---------------------------------------------------------------- 发信锁
    log("")
    log("【3】本机发信锁（%s）" % lock_dir())
    try:
        locks = sorted(fn for fn in os.listdir(lock_dir()) if fn.startswith("sent_"))
    except Exception:
        locks = []
    if not locks:
        log("      （还没有锁记录）")
    for fn in locks[-7:]:
        try:
            with open(os.path.join(lock_dir(), fn), "r", encoding="utf-8",
                      errors="replace") as f:
                body = f.read().strip()
        except Exception:
            body = "（读不到）"
        log("      %s  ←  %s" % (fn, body))

    # ---------------------------------------------------------------- 结论
    log("")
    log("【4】结论")
    if n_task == 0:
        # ⚠ 扫到 0 个任务 ≠ 一切正常：Linux 没有 PowerShell、_ps 直接返回空，
        #   n_task 必然是 0；Windows 上没装任务也是 0。旧代码把 0 并进「正常」，
        #   在 Linux 上永远报「只有一份副本一个任务」，是假结论。
        log("      ? 没扫到任何计划任务（可能未安装，或非 Windows / 无 PowerShell 时无法枚举）。")
        log("        若本机应当在跑定时任务，请手动确认：Linux 用 `crontab -l`，")
        log("        Windows 用「任务计划程序」看有没有 BTC_Strategy_DailyCheck。")
    elif n_task > 1:
        log("      ✘ 本机有 %d 个计划任务在跑本策略 —— 每个任务都会发一封邮件，这就是重复的来源。" % n_task)
        log("        只留一个：任务计划程序里删掉多余的，或用「卸载定时任务.bat」删完再重新装一次。")
    elif n_task == 1:
        log("      · 本机只有 1 个计划任务，看起来正常。")
    if n_copy > 1:
        log("      ✘ 本机有 %d 份策略副本 —— 如果它们各自都装了计划任务，就会各发一封。" % n_copy)
        log("        留一份最新的，其余删掉（或至少删掉它们的计划任务）。")
    if n_task == 1 and n_copy <= 1:
        log("      · 本机只有一份副本、一个任务。若仍然收到两封，第二封来自另一台机器")
        log("        （那台机器上的计划任务也要卸掉），或者来自邮箱侧的自动转发/分类。")
    log("")
    log("      已加机器级发信锁：同一根日线在这台机器上只允许发一封，")
    log("      即使两份副本同时跑也不会重复。锁目录见【3】。")
    log("=" * 100)


# ==============================================================================
# 5. 主流程
# ==============================================================================
def main():
    argv = sys.argv[1:]
    # ⚠ 未知参数必须报错退出：--testnet=1 / --no-trad 这类拼写会静默失效，
    #   导致「以为在测试网/以为禁止下单」实际连主网真下单。
    #   silent 是每日策略检测.bat 透传的（bat 自己用它跳过 pause），这里放行。
    _known = {"--no-mail", "--no-trade", "--live", "--refresh", "--reset-state",
              "--force-mail", "--testnet", "--doctor", "silent"}
    _bad = _unknown_args(argv, _known, ("--json", "--dump-html"))
    if _bad:
        log("✘ 无法识别的参数：%s" % " ".join(_bad))
        log("  可用参数：--live --no-trade --no-mail --testnet --force-mail --refresh "
            "--reset-state --doctor --json <路径> --dump-html <路径>")
        return 2
    no_mail = "--no-mail" in argv
    no_trade = "--no-trade" in argv
    # ⚠ 必须区分「显式 --live」和「auto_live 自动置位的 live」：
    #   pending（未参与）时只拦 cron 的自动下单，不能拦用户主动跑的 --live。
    #   两者在下面会被合并进同一个 live 变量，所以这里单独留一份来源标记。
    explicit_live = "--live" in argv
    live = explicit_live
    refresh = "--refresh" in argv
    reset = "--reset-state" in argv
    force_mail = "--force-mail" in argv
    # --testnet：强制连测试网（和 btc_trade.py 一致）。不解析会导致
    # 「--testnet --live 以为在练手、实际连主网真下单」—— 和 use_testnet 的 strict_bool
    # 修复同属环境误判，必须在此覆盖。None = 用配置值。
    # ⚠ 内存覆盖必须放在 cfg = load_config() 之后（第44轮修：原来放在 load_config 前，
    #   既触发 UnboundLocalError 崩溃，又会被随后的 load_config 重置）。
    testnet_override = True if "--testnet" in argv else None
    json_out = None
    if "--json" in argv:
        try:
            json_out = argv[argv.index("--json") + 1]
        except IndexError:
            json_out = os.path.join(HERE, "monitor_result.json")
    html_out = None
    if "--dump-html" in argv:
        try:
            html_out = argv[argv.index("--dump-html") + 1]
        except IndexError:
            html_out = os.path.join(HERE, "monitor_mail_preview.html")
        # 第48轮修：头部注释明确「本地预览用，不发邮件」，但此前只挡了 auto_live，
        # 未置 no_mail → 已启用邮件且当日未发过时 --dump-html 会真的发一封信。
        no_mail = True

    try:
        cfg = load_config()
    except Exception as e:
        # 配置文件被手改坏（多了逗号、引号没闭合）时 json.load 会抛异常。
        # 不接住的话用户只看到一段 traceback，而且邮件也不会发 —— 静默失联。
        log("=" * 100)
        log(" ✘ 配置文件读不出来：%s" % e)
        log("   %s" % CONFIG_PATH)
        log("   常见原因：JSON 语法错（多了/少了逗号、引号没闭合、末尾多一个逗号）。")
        log("   可以用 https://json.cn 之类的在线校验器定位错行；修好后重跑即可。")
        log("   （不要直接删掉它 —— 会丢掉的 API Key 和邮件设置，且默认配置与当前策略不完全一致）")
        log("=" * 100)
        _flush_log()
        return 2
    if testnet_override:
        # 主网配置 + --testnet 时，必须同步内存覆盖 cfg（与 btc_trade.main 一致）：
        # 否则 bnc 连测试网，但邮件横幅误标「实盘主网」、send_trade_alert 用
        # live|kind|bar 去重键吞掉主网真实告警、_fut_tick 查错 exchange_rules 缓存键。
        # 只改内存副本，绝不落盘。
        cfg = dict(cfg)
        cfg["binance"] = dict(cfg["binance"])
        cfg["binance"]["use_testnet"] = True
    st = cfg["strategy"]

    # 无人值守自动下单开关：定时任务注册的命令不带 --live（只发邮件），
    # 想让它自己下单就把 binance.auto_live 改成 true。默认 false，安全优先。
    # ⚠ 但「只读」参数（--no-mail / --dump-html）必须挡住 auto_live ——
    #   否则用户只想看一眼（比如 --no-mail 检查数据），却真的开了仓。
    _auto_live = strict_bool((cfg.get("binance") or {}).get("auto_live"),
                             "binance.auto_live", default=False)
    if not live and _auto_live:
        # ⚠ --json / --dump-html / --no-mail / --no-trade 是「只读/导出」语义，
        #   --refresh（仅重拉行情）/ --force-mail（仅重发信）/ --reset-state（仅清本地状态）
        #   都不是「我要下单」的指令。这些参数单独出现时，用户意图都是查/维护，
        #   绝不能因为 auto_live=true 就真的开仓（曾漏掉 refresh/reset/force-mail → 误下单）。
        #   只有「不带任何这类参数」才让 auto_live 生效（定时任务就是裸跑）。
        readonly_intent = (no_mail or html_out or json_out or no_trade
                           or refresh or force_mail or reset)
        if readonly_intent:
            log("  ℹ 本次带只读/维护参数（--no-mail/--dump-html/--json/--no-trade/"
                "--refresh/--force-mail/--reset-state），已忽略 binance.auto_live，不会下单")
        else:
            live = True
            log("  ⚠ binance.auto_live = true → 本次按 --live 执行（会真实下单）")
    if no_trade:
        live = False
        log("  ℹ --no-trade 显式禁下单：即使 --live 或 auto_live=true 也不会下单")
    warnings = []

    if reset and os.path.exists(STATE_PATH):
        os.remove(STATE_PATH)
        log("已清空本地状态 monitor_state.json")

    state = load_state()
    # 兼容旧版 state：以前存的是 {"positions": {"a": ..., "b": ...}}，现在只留一套
    prev_pos = state.get("position") or (state.get("positions") or {}).get("a") or {}

    # 「从下一笔开始参与」：配置打开且还没开始 → 当前这笔不算你的，账户就是本金
    # 用 strict_bool：bool("false")==True 会把「从当前这笔参与」误判成「尚未参与」，
    # 导致账户现值/邮件记账全错（和 enabled/auto_live 的同类坑）。
    want_pending = strict_bool(st.get("participate_from_next_trade", False),
                               "strategy.participate_from_next_trade", default=False)
    participating = bool(state.get("participating", not want_pending))
    pending = want_pending and not participating

    _pset = cfg["strategy"].get("primary_set") or [10, 30]
    _rma = cfg["strategy"].get("regime_ma", E.REGIME_MA)
    _ma_txt = ("EMA %d/%d" % (int(_pset[0]), int(_pset[1])))
    _reg_txt = ("+ SMA%d 只约束多头" % int(_rma)) if _rma else ""
    log("=" * 100)
    log(" BTC 日线趋势策略 · 每日检测")
    log(" 唯一方案：双均线 %s %s + 空头 %g× %s（无现货）"
        % (_ma_txt, _reg_txt, float(cfg["binance"]["leverage"]), E.MARGIN_CN))
    log("=" * 100)
    log("")

    # ---- 数据 ----
    log("[1/6] 拉取行情（只用当日已收盘的 K 线）")
    try:
        raw = load_bars(st["symbol"], force=refresh,
                        max_age_h=float(st.get("cache_max_age_hours", 1)))
    except Exception as e:
        # 只在「本地没有缓存 + 连不上币安」时发生。接住它，把话讲清楚：
        # 否则用户看到一段 traceback，而且邮件也不会发。
        log("=" * 100)
        log(" ✘ 行情数据拿不到：%s" % e)
        log("   本地没有可用缓存（data/BTCUSDT_1d.csv），网上也拉不下来。")
        log("   等网络恢复后重跑，或加 --refresh 强制重新下载。")
        log("=" * 100)
        _flush_log()
        return 3

    # 本机时钟校准：closed_bars 用「本机现在」判断哪根已收盘。
    # 时钟要是快了几个小时，就会把还在交易的那根当成已收盘 —— 用半成品的
    # 收盘价做决策，而且完全看不出异常。对时失败时偏移为 0，退化为原行为。
    clock_off = 0
    try:
        import btc_trade as T
        # 第48轮修：对时失败时 sync_time() 返回 None，不能拿 None 做 abs()/加法
        clock_off = T.Binance(cfg, testnet_override).sync_time() or 0
    except Exception as e:
        log("      （时钟校准跳过：%s）" % e)
    if abs(clock_off) > 600000:
        warnings.append("⚠ 本机时钟与币安服务器相差 %.1f 分钟，本次已按服务器时间修正。"
                        "建议校准系统时间，否则下单签名会报 -1021。"
                        % (clock_off / 60000.0))
        log("      ⚠ 本机时钟偏差 %.1f 分钟，已用服务器时间修正"
            % (clock_off / 60000.0))
    bars = closed_bars(raw, now_ms=int(time.time() * 1000) + clock_off)
    log("      原始 %d 根，剔除未收盘 %d 根，参与计算 %d 根"
        % (len(raw), len(raw) - len(bars), len(bars)))
    log("      最新已收盘：%s  收盘 %.2f USDT" % (fdate(bars[-1]["t"]), bars[-1]["close"]))

    # 价格合理性：下单量全部是「名义 ÷ 价格」算出来的，价格一旦错位（数据串行、
    # 单位错、拉到别的币），算出来的数量就是荒谬的，而订单照样会发出去。
    # 这里做两道闸：非正/非有限直接停；与近 30 日均价偏离 5 倍以上禁止真实下单。
    _px = bars[-1]["close"]
    if not (_px > 0) or _px != _px or _px in (float("inf"), float("-inf")):
        raise RuntimeError("最新收盘价异常（%r），拒绝继续计算仓位与订单" % _px)
    _ref30 = sum(b["close"] for b in bars[-30:]) / float(min(30, len(bars)))
    price_anomaly = False
    if _ref30 > 0 and (_px / _ref30 > 5.0 or _px / _ref30 < 0.2):
        price_anomaly = True
        warnings.append(
            "⚠ 最新收盘价 %.2f 与近 30 日均价 %.2f 相差 %.1f 倍，疑似数据错位。"
            "本次结论不可信，已禁止真实下单。" % (_px, _ref30, _px / _ref30))
        log("      ⚠ 价格与 30 日均价相差 %.1f 倍 —— 疑似数据错位，禁止真实下单" % (_px / _ref30))

    # 数据新鲜度自检：日线按 UTC 00:00 开盘，正常情况下最新已收盘那根的
    # 开盘时间距今 1.0~1.7 天。超过 3 天说明连拉取都失败了、一直在读旧缓存 ——
    # 这时结论不可信，且绝不能据此真实下单。
    lag_days = (time.time() * 1000.0 - bars[-1]["t"]) / 86400000.0
    stale = lag_days > STALE_BAR_DAYS
    if stale:
        warnings.append(
            "⚠ 行情不是最新的：最新已收盘日线是 %s，距今 %.1f 天。"
            "多半是网络拉取一直失败、只能读本地旧缓存 —— 本次结论不可信，已禁止真实下单。"
            % (fdate(bars[-1]["t"]), lag_days))
        log("      ⚠ 数据滞后 %.1f 天（阈值 %.1f 天）—— 疑似拉取失败，本次禁止真实下单"
            % (lag_days, STALE_BAR_DAYS))
    log("")

    # ---- 信号 ----
    log("[2/6] 计算当前信号")
    # 缺省字段也必须跟随回测：E.REGIME_MA 在 import 时已按本配置的 regime_ma 加载；
    # 若字段整个缺失，回测用默认 50，这里也必须用 50，不能默认 0（=关闭过滤）导致信号分叉。
    rma = st.get("regime_ma", E.REGIME_MA)
    if rma is None:                 # 显式 null：与回测一致按默认 SMA 处理（regime_long 内部也这么做）
        rma = E.REGIME_MA
    # ⚠ 必须转 int：配置若写成 ["10","30"]（JSON 手滑带引号），config_problems
    #   会因为自己做了 int() 而放行，但这里直接解包会把字符串传进 ema() →
    #   `len < "10"` 抛 TypeError，整个检测崩掉、邮件也发不出（静默失联）。
    #   而信号计算发生在 config_problems 检查之前，拦不住。这里显式转 + 兜底。
    try:
        fast, slow = int(st["primary_set"][0]), int(st["primary_set"][1])
    except (KeyError, IndexError, TypeError, ValueError) as _e:
        log("      ✘ 配置 strategy.primary_set 非法（%r）：%s"
            % (st.get("primary_set"), _e))
        log("        应为两个整数，例如 [10, 30]。本次不下单。")
        _flush_log()
        return 1
    sig = regime_long(bars, E.sig_ema_cross(bars, fast, slow), rma)
    sig = E.halving_blackout(bars, sig)
    sig = E.bear_bottom_short_block(bars, sig)
    log("      参数：双均线 EMA %d/%d" % (fast, slow))
    if rma:
        log("      趋势过滤：SMA%d 只约束多头（收盘价在均线下方时不开多、空头照做）" % int(rma))
    # 门控必须与 E.halving_blackout() 完全一致：仅 0/0 关闭，或非法区间 (s0>=s1) 不生效。
    # 旧写法 `if start and end` 在 start=0/end=30（合法：减半当日起禁多）时会静默关掉提醒。
    _h0, _h1 = E.HALVING_BLACKOUT_START, E.HALVING_BLACKOUT_END
    if not (_h0 == 0 and _h1 == 0) and 0 <= _h0 < _h1 <= 60:
        _hm = E.halving_months_since(bars[-1]["t"])
        _ss = float(cfg["strategy"].get("short_stop") or 0.0)
        _ls = float(cfg["strategy"].get("long_stop") or 0.0)
        _ss_txt = ("空头 %g%% 止损照常" % (_ss * 100)) if _ss > 0 else "⚠ 当前未设空头止损（short_stop=0）"
        if _ls > 0:
            _ss_txt += "、多头 %g%% 止损照常（触发后锁仓等信号翻转）" % (_ls * 100)
        log("      减半周期：距最近减半 %.1f 个月（%d–%d 月禁多，空头照做）" % (_hm, _h0, _h1))
        # 邮件提醒（warnings 会渲染成醒目的橙色提示框；每天这根日线只发一封，不会刷屏）
        if _h0 <= _hm < _h1:
            _prev_hm = E.halving_months_since(bars[-2]["t"]) if len(bars) >= 2 else _hm
            _tag = "【今日进入禁多窗口】" if _prev_hm < _h0 else "禁多窗口进行中"
            warnings.append(
                "⚠ 减半周期风险提醒（%s）：距最近减半 %.1f 个月，进入 %d–%d 月【大跌高发期】"
                "（历史上 2018、2022 主跌段均在此窗口）→ <b>务必禁多，不主动抄底</b>。"
                "可考虑做空，但<b>必须谨慎、等 EMA%d/%d 死叉出信号才开空</b>，不要提前反手裸空；"
                "%s。若此前持有多头，下次检测会按信号平掉（不是减半日强制平仓）。"
                % (_tag, _hm, _h0, _h1, fast, slow, _ss_txt))
        elif 0 <= _hm < 1:
            warnings.append(
                "⚠ 减半当月提醒：距最近减半 %.1f 个月。按现行规则减半月无特殊操作，"
                "EMA%d/%d + SMA%d + %s 执行（实测减半月做空无 edge，不做反手）；"
                "下一次【大跌高发期 / 禁多窗口】在减半后第 %d–%d 个月，届时务必禁多、谨慎等信号做空。"
                % (_hm, fast, slow, int(rma), _ss_txt, _h0, _h1))
        elif _h0 - 1 <= _hm < _h0:
            warnings.append(
                "⚠ 减半周期预告：距最近减半 %.1f 个月，约 %.1f 个月后进入 %d–%d 月【大跌高发期 / 禁多窗口】"
                "→ 届时禁多、不抄底；可留意做空机会但必须等 EMA 死叉信号，不要提前反手。"
                "持有多头会在进入窗口后的首次检测按信号平掉。"
                % (_hm, _h0 - _hm, _h0, _h1))
    # 熊底不做空（第52轮，与回测 E.bear_bottom_short_block 同口径）：状态与触发日进日志，
    # 生效中在邮件规则行说明（见 regime_txt）；触发当天加一条橙色提醒（state 去重防刷屏）。
    _bbs = float(cfg["strategy"].get("bear_bottom_start_month") or 0)
    _bbd = float(cfg["strategy"].get("bear_bottom_dd") or 0)
    if _bbs > 0 and 0 < _bbd < 1:
        _bb = E.bear_bottom_info(bars)
        if _bb["active"]:
            log("      熊底不做空：已触发（%s，距峰回撤 %.1f%% ≥ %.0f%%）→ 空头锁定，%s 恢复做空"
                % (_bb["trig"], _bb["dd"] * 100, _bbd * 100, _bb["until"]))
            _bb_state = state.setdefault("bear_bottom_notice", {})
            if _bb_state.get("trig") != _bb["trig"]:
                # 只在真的会发邮件时才登记「已提醒」（--no-mail/--dump-html 演练不落盘，
                # 否则正式运行会漏发这条一次性提醒）。
                if not no_mail:
                    _bb_state["trig"] = _bb["trig"]
                    save_state(state)
                warnings.append(
                    "⚠ 熊底已确认（%s，距峰回撤 %.1f%% ≥ %.0f%%）→ 按「熊底不做空」规则："
                    "空头信号清 0，<b>已持空头会在下次检测按信号平仓锁定利润</b>；"
                    "整个牛市不再做空，%s（下一轮顶部窗口开启）才恢复。"
                    % (_bb["trig"], _bb["dd"] * 100, _bbd * 100, _bb["until"]))
        else:
            log("      熊底不做空：未触发（减半后 %.1f 月、距峰回撤 %.1f%%，阈值 %d 月 / %.0f%%）"
                % (E.halving_months_since(bars[-1]["t"]),
                   (1.0 - bars[-1]["close"] / max(b["close"] for b in bars)) * 100,
                   int(_bbs), _bbd * 100))
    log("")

    # ---- 4 年周期窗口切换提醒（第51轮，strategy.cycle_calendar 可关）：----
    # 切窗当天在 warnings 里带一条橙色提示（state.cycle_window 去重，只报一次）；
    # 常驻日历卡片在邮件里每次都有，两者互补。只做资金提醒，不影响交易信号。
    if strict_bool(cfg["strategy"].get("cycle_calendar"), "strategy.cycle_calendar", default=True):
        try:
            _cwc, _cwn, _cwr, _cwnh = _cycle_windows(int(time.time() * 1000))
            if _cwc:
                log("      周期窗口：【%s】至 %s（距下次减半 %s）"
                    % (_cwc["name"], fdate(_cwc["end"]),
                       fdate(_cwnh) if _cwnh else "未知"))
                if state.get("cycle_window") != _cwc["name"]:
                    warnings.append(
                        "🔄 周期窗口切换：进入【%s】（至 %s，距下次减半约 %d 天）—— %s"
                        % (_cwc["name"], fdate(_cwc["end"]),
                           max(0, int(round((_cwnh - int(time.time() * 1000)) / float(E.DAY_MS)))) if _cwnh else 0,
                           _cwc["advice"]))
                    state["cycle_window"] = _cwc["name"]
        except Exception as _cwe:
            log("      周期窗口计算失败（不影响主流程）：%s" % str(_cwe)[:120])

        # ---- 周期关键事件/区域提醒（第52轮新增、第53轮精简为「牛顶区域/熊底区域」）：----
        # 单日事件（减半日）±7 天每天提醒；区域事件（牛顶/熊底）进行中每天提醒、
        # 开始前 7 天预告。warnings 每次重新构造，无需 state 去重。
        try:
            for _ev_kind, _ev_d, _ev_nm, _ev_rng, _ev_brief, _ev_adv in _cycle_events(
                    int(time.time() * 1000)):
                if _ev_kind == "zone":
                    _when = "进行中（%s，剩 %d 天）" % (_ev_rng, _ev_d)
                elif _ev_kind == "zone_in":
                    _when = "即将进入（%s，%d 天后开始）" % (_ev_rng, _ev_d)
                else:
                    _when = ("%s（预计 %s）" % ("还有 %d 天" % _ev_d if _ev_d > 0
                                               else ("就是今天" if _ev_d == 0
                                                     else "%d 天前" % -_ev_d), _ev_rng))
                warnings.append(
                    "📅 周期提醒【%s】%s：%s。<br>%s"
                    % (_ev_nm, _when, _ev_brief, _ev_adv))
                log("      周期事件：%s %s" % (_ev_nm, _when))
        except Exception as _eve:
            log("      周期事件计算失败（不影响主流程）：%s" % str(_eve)[:120])

    # ---- 持仓与盈亏 ----
    log("[3/6] 推演当前持仓（成本价 / 现价 / 浮动盈亏）")
    nb = raw[len(bars)] if len(raw) > len(bars) else None
    pos = derive_position(bars, sig, cfg, "当前策略", pending=pending,
                          next_bar=nb,
                          since=state.get("participate_from"))
    # ⚠ participate_from_next_trade=false（「当前这笔就算我参与了」）时，旧代码从不写
    #   participate_from → since 恒为 None → 滚仓链（realized_since/part_n/acc）永不累计，
    #   平仓后账户又退回本金。补上起点：有持仓用该笔入场日，空仓用今天（下一笔起计入）。
    if not pending and not state.get("participate_from"):
        _pf = pos.get("entry_date") or fdate(bars[-1]["t"])
        state["participate_from"] = _pf
        pos = derive_position(bars, sig, cfg, "当前策略", pending=pending,
                              next_bar=nb, since=_pf)
    _lev = float(cfg["binance"]["leverage"])
    # 第44轮修：ISOLATED 配置下不再无条件印「CROSSED 全仓实际约」
    _cross_cfg = (" / CROSSED 全仓实际约 %+.1f%%" % (-crossed_liq_pct(cfg) * 100)
                  if is_crossed(cfg) else "")
    log("      配置：%s（逐仓保守爆仓线 %+.1f%%%s）· 波动率目标 %.1f%% · 敞口上限 %.2f× · %s"
        % ("双腿合约 %g× %s" % (_lev, E.MARGIN_CN) if E.LONG_ON_FUT
           else "多头现货 · 空头合约 %g× %s" % (_lev, E.MARGIN_CN),
           100.0 / _lev, _cross_cfg, float(cfg["strategy"]["vt"]) * 100,
           float(cfg["strategy"]["exposure_cap"]),
           ("SMA%d 只约束多头" % int(rma)) if rma else "无均线过滤"))
    if pending:
        if pos["dir"] == 0:
            _jc = pos.get("just_closed")
            log("      参与状态：尚未开始 —— %s，账户就是本金 %.0f U"
                % (("上一笔 %s 开的%s已在 %s 开盘平仓" % (_jc["entry_date"], sig_text(_jc["dir"]),
                                                    _jc["exit_date"])) if _jc else "当前空仓",
                   pos["base"]))
        else:
            log("      参与状态：尚未开始 —— 当前这笔（%s 开的%s）你没有实际持仓，不计入账户"
                % (pos["entry_date"] or "—", sig_text(pos["dir"])))
    log("      %s" % ("-" * 92))
    log("      " + E.row([("方案", 18, "left"), ("持仓", 6, "center"), ("成本价", 12, "right"),
                          ("现价", 12, "right"), ("浮动盈亏", 14, "right"),
                          ("收益率", 10, "right"), ("持有", 8, "right")]))
    log("      " + "-" * 92)
    if pos["dir"] == 0:
        log("      " + E.row([(pos["tag"], 18, "left"), ("空仓", 6, "center"),
                              ("-", 12, "right"), ("%.2f" % pos["cur_px"], 12, "right"),
                              ("-", 14, "right"), ("-", 10, "right"), ("-", 8, "right")]))
    else:
        log("      " + E.row([(pos["tag"], 18, "left"), (sig_text(pos["dir"]), 6, "center"),
                              ("%.2f" % pos["entry_px"], 12, "right"),
                              ("%.2f" % pos["cur_px"], 12, "right"),
                              (money(pos["upnl"]) + " U", 14, "right"),
                              (pct(pos["upnl_pct"]), 10, "right"),
                              ("%d 天" % pos["hold_days"], 8, "right")]))
    log("      " + "-" * 92)
    if pos["dir"] != 0:
        log("      %s：数量 %.6f BTC · 入场名义 %.2f U（敞口 %.2f×）· 市值 %.2f U"
            % (pos["tag"], pos["qty"], pos["notional"], pos["expo"], pos["mkt_value"]))
    if pos["pending"]:
        if pos["dir"] == 0:
            log("      %s：账户现值 %.2f U（%.2f 倍）—— 空仓中，本金 %.0f U 全额在手，下一笔信号起计入并开始滚仓"
                % (pos["tag"], pos["now_equity"], pos["now_mult"], pos["base"]))
        else:
            log("      %s：账户现值 %.2f U（%.2f 倍）—— 本金 %.0f U，当前这笔未参与，浮盈 %s 不计入"
                % (pos["tag"], pos["now_equity"], pos["now_mult"], pos["base"], money(pos["upnl"])))
    else:
        if pos.get("realized_since"):
            log("      %s：本金 %.0f + 已实现 %s + 浮盈 %s = 账户现值 %.2f U（%.2f 倍）"
                % (pos["tag"], pos["base"], money(pos["realized_since"]),
                   money(pos["upnl"]), pos["now_equity"], pos["now_mult"]))
        else:
            log("      %s：本金 %.0f + 浮盈 %s = 账户现值 %.2f U（%.2f 倍）"
                % (pos["tag"], pos["base"], money(pos["upnl"]),
                   pos["now_equity"], pos["now_mult"]))
    log("      %s：回测全程参考 滚仓 %.0f U（%.1f 倍）· 固定本金 %.0f U（%.1f 倍）"
        % (pos["tag"], pos["comp_equity"], pos["comp_mult"],
           pos["equity"], pos["equity"] / pos["base"] if pos["base"] else 0.0))
    log("      %s：回测 %d 笔 · 胜率 %.0f%% · 盈亏比 %.1f · 最大回撤 %.1f%% · 最长水下 %d 天"
        % (pos["tag"], pos["closed_n"], pos["win_rate"] * 100, pos["pl_ratio"],
           pos["mdd"] * 100, pos["uw"]))
    log("")

    # ---- 变更检测 ----
    log("[4/6] 仓位变更检测")
    changes = []
    old = prev_pos.get("sig")
    if old is None:                           # 首次运行：与上一根 K 线比
        old = sig[-2] if len(sig) >= 2 else 0
    if pos["dir"] != old:
        changes.append("%s → %s" % (sig_text(old), sig_text(pos["dir"])))
        log("      ⚠ %s → %s" % (sig_text(old), sig_text(pos["dir"])))
    else:
        log("      · 维持 %s" % sig_text(pos["dir"]))
    if not changes:
        log("      仓位无变化")
    log("")

    # 参与起点翻转放在 [6/6] 的 live_enabled 之后：手动 --live 强制进场只有在
    # 「确实具备下单条件」（bnc 就绪、账户快照读到、非滞后/错价、enabled=true）时
    # 才允许把 participating 落盘。否则 bnc=None / 读账户失败时误翻参与状态 →
    # 实盘一笔没下，邮件却按这笔滚仓记账，且次日 _need_account=False 永不补开。
    # 信号翻转本身（pos["dir"] != old）仍按邮件推演口径立即计入。

    # ---- 风控 ----
    log("[5/6] 风控检查")
    _tb = (nb if pos.get("entry_today") else None)
    if pos["dir"] > 0:
        # 多头：只有走合约才有爆仓线；现货多头没有风控可查
        sr = (long_risk(bars, sig, cfg, entry_px=pos.get("entry_px"),
                        entry_i=pos.get("entry_i"), today_bar=_tb)
              if E.LONG_ON_FUT else None)
    else:
        sr = short_risk(bars, sig, cfg, entry_px=pos.get("entry_px"),
                        entry_i=pos.get("entry_i"), today_bar=_tb)
    if sr:
        # 用 pos 里的真实成本价（止损重开后 sr 按信号段推的会偏）
        _ep = pos.get("entry_px") or sr["entry_px"]
        _liq = sr["liq_px"]
        if sr["kind"] == "long":
            log("      多头腿（合约）：入场 %s @ %.2f，期间最低 %.2f，最大逆行 %s，爆仓价 %.2f"
                % (pos.get("entry_date") or sr["entry_date"], _ep, sr["peak"],
                   pct(sr["adverse"]), _liq))
        else:
            log("      空头腿：入场 %s @ %.2f，期间最高 %.2f，最大逆行 %s，爆仓价 %.2f"
                % (pos.get("entry_date") or sr["entry_date"], _ep, sr["peak"],
                   pct(sr["adverse"]), _liq))
        if pos.get("stop_px"):
            # 第44轮补齐多头：多头止损价高于爆仓价、市价卖出；空头低于爆仓价、市价买回
            _is_long = sr["kind"] == "long"
            _sp_pct = float(pos.get("long_stop" if _is_long else "short_stop") or 0.0) * 100
            _gap = (((pos["stop_px"] / _liq - 1.0) if _is_long
                     else (_liq / pos["stop_px"] - 1.0)) * 100) if _liq else 0.0
            log("      止损价 %.2f（逆行 %.0f%% 市价%s）—— 比爆仓价%s %.2f%%"
                % (pos["stop_px"], _sp_pct, "卖出" if _is_long else "买回",
                   "高" if _is_long else "低", _gap))
        _cross_log = liq_dual_txt(cfg, pos.get("expo") or pos.get("expo_now"))
        log("      距 %d× 逐仓保守爆仓线还有 %.2f pp%s%s"
            % (int(sr["lev"]), sr["margin"] * 100,
               ("；" + _cross_log) if _cross_log else "",
               "  ← 余量不足！" if sr["margin"] < 0.05 else ""))
        if sr["margin"] < 0.05:
            warnings.append("%s腿距爆仓线仅 %.2f pp，请检查杠杆是否超过 %d×。"
                            % ("多" if sr["kind"] == "long" else "空",
                               sr["margin"] * 100, int(sr["lev"])))
    else:
        log("      当前无合约持仓，无需爆仓检查")
    log("")

    # ---- 下单计划 ----
    import btc_trade as T
    # 配置非法（比如 symbol 不是 XXXUSDT）时 T.Binance() 会抛异常。
    # 这里必须接住：不下单可以，但**邮件要照发**（带上警告），
    # 否则用户只看到「脚本崩了」，根本不知道是配置写错了。
    bnc = None
    try:
        # 传 testnet_override：--testnet 必须真正覆盖配置，否则会误连主网真下单。
        bnc = T.Binance(cfg, testnet_override)
    except Exception as e:
        log("      ✘ 下单模块初始化失败：%s" % e)
        log("        → 本次不下单，邮件照发。请检查 monitor_config.json 的 binance.symbol。")
        warnings.append("⚠ 下单模块初始化失败（%s）→ 本次未下单。"
                        "请检查 monitor_config.json 的 binance.symbol（必须是 XXXUSDT）。" % e)
    ref_price = bars[-1]["close"]
    # ---- 是否要查币安账户（用户要求：非必要不查，省 API 权重）----
    # K 线走 data-api.binance.vision 不占权重；只有账户接口（positionRisk/account/
    # openOrders）才耗权重。所以只在「真要动手」时才查：
    #   ① 信号翻转（changes 非空）→ 要开/平/换向
    #   ② 手动 --live（强制进场）
    #   ③ 上次下单有错（trade_state.last_error）→ 需补单/核对
    #   ④ 开了 resize_on_drift（每日再平衡模式）
    #   ⑤ 引擎推演的持仓变了（entry_date 与上次记录不同：典型是空头止损后重进）
    #   ⑥ 脚本建档非空 / 上次检测到手动仓 → 必须每天核对真实仓位是否被手动平/改，
    #      否则「只认自己开出的仓」的归属守卫根本不会触发（用户手动平了也发现不了）。
    _need_account = bool(changes) or explicit_live
    if not _need_account and strict_bool(cfg["binance"].get("resize_on_drift"),
                                         "binance.resize_on_drift", default=False):
        _need_account = True
    if not _need_account:
        try:
            _tst = T.load_trade_state() or {}
            if _trade_state_needs_account(_tst):
                _need_account = True
        except Exception:
            pass
    if not _need_account and (not pending) and pos["dir"] != 0:
        _pe = (state.get("position") or {}).get("entry_date")
        if _pe and pos.get("entry_date") and pos["entry_date"] != _pe:
            _need_account = True
    _acct_snap = None
    if bnc is not None and _need_account:
        try:
            _acct_snap = T.snapshot(bnc, ref_price)
        except Exception as e:
            log("      ✘ 读取币安账户失败：%s" % e)
            warnings.append("⚠ 读取币安账户失败（%s）→ 本次跳过仓位核对" % e)
    # ⚠ enabled 必须严格解析：bool("false")==True 会让「想关闭」变成「真下单」
    _enabled_ok = strict_bool(cfg["binance"].get("enabled"), "binance.enabled", default=False)
    block_live = ((bnc is None) or (_need_account and _acct_snap is None)
                  or stale or price_anomaly)
    # ⚠ 「尚未参与」时绝不自动下单 —— participate_from_next_trade=true 的语义是：
    #   当前这段历史行情不算你的（你没真持仓），要等【信号翻转】后按本金进场。
    #   以前这里漏了 pending 检查 → 邮件说「本轮不参与」，cron 却照常开仓，前后矛盾：
    #   用户看着邮件以为没下单，账户里却多了仓位。现在下单闸必须同时满足 not pending。
    #   ⚠ 只拦 cron 的 auto_live 自动路径；用户显式 --live（手动强制进场）不受此限。
    #   explicit_live 是命令行 --live 的原始标记，auto_live 置位的 live 不带它。
    # ⚠ 手动 --live 强制进场的「参与起点」翻转必须在生成 orders 之前完成，且必须
    #   先确认 bnc / 账户快照 / 非滞后错价 / enabled 全都就绪：否则账户读不到时
    #   也会把 participating 落盘 → 实盘一笔没下，邮件却按这笔滚仓记账，
    #   次日 _need_account=False 永不补开（与真实仓位永久分叉）。
    _can_manual_enter = (_enabled_ok and bool(live) and not block_live
                         and bnc is not None and _need_account
                         and _acct_snap is not None and (not pending or explicit_live))
    # 第46轮修：若本轮翻转了参与起点，但随后 T.preview 抛异常导致计划没算完整、
    # 实际不下单，必须把参与起点回滚，否则「实盘一笔没下却已按这笔滚仓记账，
    # 次日 _need_account=False 永不补开」（#153 同类回归）。
    _entered_this_run = False
    _prev_participate_from = state.get("participate_from")
    _prev_now_equity = pos.get("now_equity")
    _prev_now_mult = pos.get("now_mult")
    if pending and pos["dir"] != 0 and (pos["dir"] != old or _can_manual_enter):
        _entered_this_run = True
        participating, pending = True, False
        pos["pending"] = False
        pos["now_equity"] = pos["base"] + pos["upnl"]
        pos["now_mult"] = pos["now_equity"] / pos["base"] if pos["base"] else 1.0
        # 记住参与起点：之后平掉的每一笔都要累计进账户，不能平仓当天退回本金
        state["participate_from"] = pos["entry_date"]
        log("      ▶ 从这笔开始参与：本金 %.0f USDT 已计入账户。" % pos["base"])
        log("")

    if bnc is None:
        orders = ["✘ 下单模块初始化失败，本次不下单（详见警告）"]
        notes = []
    elif not _need_account:
        orders, notes = build_order_plan(pos, cfg, bnc, ref_price, no_account=True)
    elif _acct_snap is None:
        orders = ["✘ 读取账户失败，本次跳过仓位核对（详见警告）"]
        notes = []
    else:
        orders, notes = build_order_plan(pos, cfg, bnc, ref_price, snap=_acct_snap)
    # build_order_plan 内 T.preview 抛异常时只写 notes「读取账户失败 → 跳过下单」，
    # 但 live_enabled 不看 notes → 仍会真实下单，与「跳过下单」的承诺相反。
    # 计划没算完整就绝不下单（宁可不下单，也不要下错单）。
    _plan_blocked = any(str(n).startswith("读取账户失败") for n in notes)
    if _plan_blocked:
        block_live = True
    live_enabled = (_enabled_ok and bool(live) and not block_live and bnc is not None
                    and _need_account and _acct_snap is not None
                    and (not pending or explicit_live))
    # 第48轮修：#189 回滚条件太窄 —— 除 T.preview 异常外，信号翻转 + 读账户失败/stale/
    # 错价/bnc 未就绪时 live_enabled 同样为 False，实盘零下单却已按该笔滚仓记账。
    # 演练模式（live=False）不回滚，保持邮件推演口径；自动下单模式只要没真下单就回滚。
    _must_rollback = _plan_blocked or (_enabled_ok and bool(live) and not live_enabled)
    if _must_rollback and _entered_this_run:
        participating, pending = False, True
        pos["pending"] = True
        pos["now_equity"] = _prev_now_equity
        pos["now_mult"] = _prev_now_mult
        if _prev_participate_from is None:
            state.pop("participate_from", None)
        else:
            state["participate_from"] = _prev_participate_from
        log("      ↩ 本轮未真实下单（%s），已回滚参与起点翻转（不计入账户）"
            % ("执行计划读取账户失败" if _plan_blocked else "下单闸拦截"))
        # 第49轮修：orders/notes 是回滚前按「已参与」生成的，必须重算，否则邮件
        # 执行计划仍写开仓/挂止损，与「尚未参与·本轮无需操作」及标题「·未参与」矛盾。
        if bnc is not None and _acct_snap is not None:
            orders, notes = build_order_plan(pos, cfg, bnc, ref_price, snap=_acct_snap)
        else:
            orders, notes = build_order_plan(pos, cfg, bnc, ref_price, no_account=True)

    if _enabled_ok and live and not _need_account:
        log("[6/6] 本轮无信号变化（也无需核对账户）→ 不查币安账户、不下单（省 API 权重）。")
    if _enabled_ok and live and pending and not explicit_live:
        log("[6/6] 尚未参与：当前这段历史行情不算你的，等信号翻转后按本金进场 → "
            "本轮不下单（只发计划）。")
    if _enabled_ok and live and pending and explicit_live:
        log("[6/6] ⚠ 手动 --live 强制进场：当前仍是未参与状态，但你显式要求下单 → "
            "按真实账户执行（等信号翻转的自动保护仅对 cron 生效）。")
    if _enabled_ok and live and block_live:
        # 第45轮修：按真实原因输出（以前非 stale 一律写「价格疑似错位」，
        # 读账户失败/初始化失败时误导排障）
        if stale:
            _blk_why = "数据滞后 %.1f 天" % lag_days
        elif price_anomaly:
            _blk_why = "价格疑似错位"
        elif bnc is None:
            _blk_why = "下单模块未就绪（初始化失败）"
        elif _plan_blocked:
            _blk_why = "执行计划读取账户失败（预览未完成）"
        elif _need_account and _acct_snap is None:
            _blk_why = "读取币安账户失败"
        else:
            _blk_why = "风控拦截"
        log("[6/6] %s，已跳过真实下单（只给计划）" % _blk_why)
    _live_bad = False
    if live_enabled:
        log("[6/6] 真实下单已开启，执行中 ...")
        done = execute_plan(pos, cfg, bnc, ref_price, live,
                            bar_date=fdate(bars[-1]["t"]),
                            sig_label=sig_text(pos["dir"]))
        for d in done:
            log("      " + d)
        # 执行失败要让进程退出码非 0：cron / 监控只看退出码，返回 0 会被当成功。
        _live_bad = any(("✘" in d) or ("缺少 API Key" in d) for d in done)
        orders = orders + ["执行结果：" + d for d in done]
    else:
        log("[6/6] 执行计划（演练模式，不会真实下单）")
        for a in orders:
            log("      · " + a)
        for nt in notes:
            log("      " + nt)
    log("")

    # 减半禁多窗口：在「建议考虑做空」的提醒里补上参考保证金 / 止损价 / 爆仓价，
    # 方便判断开空要占多少保证金、留多少缓冲。真实金额只用真实账户权益，绝不拿推演本金算。
    _hm_now = (E.halving_months_since(bars[-1]["t"])
               if not (_h0 == 0 and _h1 == 0) and 0 <= _h0 < _h1 <= 60 else -1.0)
    if _h0 <= _hm_now < _h1:
        _lev = float(cfg["binance"].get("leverage", 2.0) or 2.0)
        _expo = float(pos.get("expo_now") or pos.get("expo") or 0.0)
        _sf = short_size_factor(_lev, _expo)
        # 不能用 `or 0.05`：short_stop=0（显式关闭止损）会被当成 5%，
        # 提醒里凭空报一个根本不会挂的止损价；改成 4% 时也会标成 5% 误导风控。
        _ss = float(cfg["strategy"].get("short_stop") or 0.0)
        _spx = ref_price * (1.0 + _ss)
        _lpx = ref_price * (1.0 + 1.0 / max(_lev, 1.0))
        _ratio = _expo * _sf / max(_lev, 1.0)
        _eq = float(_acct_snap.get("equity") or 0.0) if _acct_snap else 0.0
        if _eq > 0:
            _notional = _eq * _expo * _sf
            _margin = _notional / max(_lev, 1.0)
            _buf = _eq - _margin
            _money = ("按真实账户权益 <b>%.2f USDT</b> × 敞口 %.2f× × 做空系数 %.2f = 名义 %.2f USDT，"
                      "%g× 占用<b>保证金 ≈ %.2f USDT</b>（占权益 %.0f%%），剩余缓冲 ≈ %.2f USDT。"
                      % (_eq, _expo, _sf, _notional, _lev, _margin, _ratio * 100, _buf))
        else:
            _money = ("本轮为省 API 权重未读账户：保证金 ≈ <b>真实权益 × 敞口 %.2f × 做空系数 %.2f ÷ %g×"
                      " ≈ 真实权益的 %.0f%%</b>，剩余缓冲 ≈ 权益的 %.0f%%（具体金额代入「真实账户」卡片权益）。"
                      % (_expo, _sf, _lev, _ratio * 100, (1.0 - _ratio) * 100))
        _stop_txt = (("<b>%g%% 止损触发价 ≈ %.2f</b>（逆行 %g%% 市价买回）"
                      % (_ss * 100, _spx, _ss * 100))
                     if _ss > 0 else "<b>⚠ 当前未设空头止损（short_stop=0）</b>")
        warnings.append(
            "⚠ 做空参考保证金（按当前价 %.2f 估算，非下单指令）：%s"
            "若此刻按该价开空，%s，"
            "<b>%g× 逐仓保守强平价 ≈ %.2f</b>（逆行 +%.0f%%）%s；"
            "已持仓请以「真实账户」卡片的实际成本价与止损价为准。"
            % (ref_price, _money, _stop_txt, _lev, _lpx, 100.0 / max(_lev, 1.0),
               ("；" + liq_dual_txt(cfg, _expo, "上涨")) if is_crossed(cfg) else ""))

    res = {
        "cfg": cfg, "bars": bars, "bar_date": fdate(bars[-1]["t"]),
        "close": bars[-1]["close"], "position": pos, "changes": changes,
        "short_risk": sr, "orders": orders, "notes": notes,
        "warnings": warnings, "live_enabled": live_enabled,
        # 真实账户卡片要用：bnc 读余额/持仓/挂单，ref_price 算现货市值（双腿合约下不参与）
        "bnc": bnc, "ref_price": ref_price,
        # 账户快照复用：本轮查过就传给邮件卡片，避免同一轮重复读账户；
        # 没查就带 acct_cache（上次查询结果），卡片显示「上次查询」。
        # ⚠ queried 必须是「本轮真的拿到快照」，不能用 _need_account：
        #   _need_account=True 但 snapshot 失败时，卡片会以 queried=True 再打一次
        #   snapshot + fut_open_orders，违背省权重、正是 418 限流诱因。
        "acct_snap": _acct_snap, "acct_queried": _acct_snap is not None,
        "acct_cache": state.get("acct_cache"),
    }

    # ---- 邮件 ----
    # 标题刻意做短：QQ 邮箱等客户端标题栏很窄，长标题会被截成「...持有做」，
    # 关键信息（日期/信号/是否变仓）反而看不到。完整策略名和详情都在邮件正文里。
    # 需要自定义短标签可配 email.subject_tag（默认 BTC）。
    # 熊底禁空状态在这里算好放进 res（build_mail_html 没有 bars 作用域）。
    _bb_cfg_main = (float(cfg["strategy"].get("bear_bottom_start_month") or 0),
                    float(cfg["strategy"].get("bear_bottom_dd") or 0))
    res["bear_bottom"] = (E.bear_bottom_info(bars)
                          if (_bb_cfg_main[0] > 0 and 0 < _bb_cfg_main[1] < 1) else None)
    tag = cfg["email"].get("subject_tag") or "BTC"
    _d = res["bar_date"]
    _short_date = _d[5:] if len(_d) >= 10 else _d      # 2026-11-22 -> 11-22
    _sig = sig_text(pos["dir"])
    if changes:
        # changes 形如「做空 → 做多」，本身很短，直接放进标题
        subject = "[%s] %s %s" % (tag, _short_date, "→".join(changes))
    elif pending:
        subject = "[%s] %s %s·未参与" % (tag, _short_date, _sig)
    else:
        subject = "[%s] %s %s·不变" % (tag, _short_date, _sig)

    log("      标题：%s" % subject)

    mail_html = build_mail_html(res)
    if html_out:
        with open(html_out, "w", encoding="utf-8") as f:
            f.write(mail_html)
        log("      邮件正文已另存：%s" % html_out)

    # 同一根已收盘日线只发一封，两道闸：
    #   ① 本文件夹的 monitor_state.json（last_mailed_bar）
    #   ② 本机共用的锁文件 %LOCALAPPDATA%\BTC_Strategy\sent_<日期>.lock
    #      同一台机器上就算有两份策略副本、两个计划任务同时跑，也只有一份能发出去
    mailed_bar = state.get("last_mailed_bar")
    dup = (mailed_bar == res["bar_date"]) and not force_mail
    skip_state_save = False   # 被本机其他副本抢先发信时置 True，避免旧 state 覆盖新值

    if no_mail:
        ok, info = False, "已跳过（--no-mail）"
    # ⚠ --force-mail 必须能穿透「只在变仓时发信」：否则用户显式要求强发却被静默吞掉，
    #   和下面 dup 分支已用 `not force_mail` 的处理保持一致。
    elif strict_bool(st.get("mail_only_on_change"), "strategy.mail_only_on_change",
                     default=False) and not changes and not force_mail:
        ok, info = False, "已跳过（信号未变；要强发请加 --force-mail）"
    elif dup:
        ok, info = False, ("已跳过（%s 这根日线已经发过邮件，防重复；要强发请加 --force-mail）"
                           % res["bar_date"])
        log(("  ✔ " if ok else "  ✘ ") + info)
        log("  上次发信时间：%s" % (state.get("last_mail_at") or "—"))
    else:
        got, lock_path, owner = (True, None, "")
        if not force_mail:
            got, lock_path, owner = claim_mail_slot(res["bar_date"])
        if not got:
            ok, info = False, ("已跳过（%s 这根日线本机已有一份策略副本发过信）"
                               % res["bar_date"])
            log("  ✘ " + info)
            log("  占用者：%s" % owner)
            log("  想只留一份：删掉多余的文件夹，或删掉多余的计划任务。")
            skip_state_save = True   # 本进程什么都没做，别用旧 state 覆盖别人的
        else:
            log("正在发送邮件 ...")
            ok, info = send_mail(cfg, subject, mail_html)
            log(("  ✔ " if ok else "  ✘ ") + info)
            if ok:
                state["last_mailed_bar"] = res["bar_date"]
                state["last_mail_at"] = fdt()
            else:
                release_mail_slot(lock_path)

    # ---- 状态落盘 ----
    # ⚠ position.sig 是「上一次成功通知过的方向」，只用于下次算 changes。
    #   旧代码不管邮件发没发出去都推进 sig → 变仓当天 SMTP 失败后，下次重跑
    #   old == 新方向 → changes=[] → 邮件变成「不变」，那封「变仓提醒」永远丢了。
    #   只在真正发出去（ok）时才推进；--no-mail 预览/发信失败都保持旧 sig，下次照常提醒。
    if ok:
        state["position"] = {"sig": pos["dir"], "entry_date": pos["entry_date"],
                             "entry_px": pos["entry_px"], "qty": pos["qty"]}
    state["participating"] = participating
    state.pop("positions", None)          # 清掉旧版的双方案结构
    state["last_run"] = fdt()
    state["last_bar"] = res["bar_date"]
    if changes:
        # 第50轮修：state 若被外部改坏（alerts 不是 list），.append 会 AttributeError
        # 崩掉主流程——违背「告警绝不拖垮主流程」铁律，先归一再追加。
        if not isinstance(state.get("alerts"), list):
            state["alerts"] = []
        state["alerts"].append({"at": fdt(), "changes": changes})
        state["alerts"] = state["alerts"][-50:]
    if _acct_snap is not None:
        state["acct_cache"] = {
            "at": fdt(), "equity": _acct_snap.get("equity"),
            "fut_amt": _acct_snap.get("fut_amt"),
            "fut_entry": _acct_snap.get("fut_entry"),
            "fut_upnl": _acct_snap.get("fut_upnl"),
            "available": _acct_snap.get("available"),
        }
    # ⚠ 被本机其他副本抢先发信时，本进程启动时加载的 state 是旧值，
    #   直接落盘会把人家刚写的 last_mailed_bar 覆盖回去 → 后续重跑重复发信。
    #   但**整份跳过保存**更糟（2026-12-25 第21轮修）：本副本的
    #   participating / participate_from / position / acct_cache 永远不落盘 →
    #   参与起点每天被「当前持仓 entry_date」重新推导（账户现值永远停在本金附近、
    #   不滚仓），而且 last_mailed_bar 不落盘 → 稍后重跑会把这根日线再发一遍（重复邮件）。
    #   现在：重新读磁盘上的 state，保留对方写的发信标记，其余字段用本次结果合并后落盘。
    if not skip_state_save:
        save_state(state)
    else:
        try:
            disk = load_state() or {}
            save_state(_merge_state_for_skip(state, disk, res["bar_date"]))
        except Exception as e:
            log("      ⚠ 合并写入 state 失败（%s）—— 本次参与进度未落盘" % e)

    _flush_log()

    if json_out:
        with open(json_out, "w", encoding="utf-8") as f:
            json.dump({"run_at": fdt(), "bar_date": res["bar_date"], "close": res["close"],
                       "position": pos, "changes": changes,
                       "short_risk": sr, "orders": orders, "warnings": warnings,
                       "mail_ok": ok, "mail_info": info}, f, ensure_ascii=False, indent=2)
        log("结果已写入 %s" % json_out)

    log("")
    log("=" * 100)
    # 退出码：0 成功；4 邮件发送失败；5 真实下单未成功。
    # 以前一律 return 0 —— SMTP 重试耗尽、实单失败/未对齐，cron 和外部监控都以为成功。
    # 注意「已跳过 / 未启用」不算失败（--no-mail、信号未变、防重复、邮件关闭）。
    _mail_failed = (not ok) and not (info.startswith("已跳过")
                                     or info.startswith("邮件未启用"))
    if _live_bad:
        log("✘ 退出码 5：真实下单未成功（详见上方执行结果 / trade_log.csv）")
        return 5
    if _mail_failed:
        log("✘ 退出码 4：邮件发送失败（%s）" % info)
        return 4
    return 0


if __name__ == "__main__":
    if "--doctor" in sys.argv[1:]:
        # 重复邮件诊断：只读，不发信、不改状态
        try:
            doctor()
        except Exception:
            log(traceback.format_exc())
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write("\n" + "=" * 100 + "\n")
                f.write("诊断运行时间：%s\n" % fdt())
                f.write("\n".join(LOG_BUF) + "\n")
        except Exception:
            pass
        sys.exit(0)

    try:
        sys.exit(main())
    except Exception:
        err = traceback.format_exc()
        log("")
        log("=" * 100)
        log(" ✘ 本次运行异常终止（邮件不会发出）。下面是原因：")
        log("   常见于：配置文件被改坏、行情数据异常、依赖的 CSV 损坏。")
        log("   先看这段日志的最后几行定位；改过 monitor_config.json 的话优先查它。")
        log("-" * 100)
        # ⚠ 必须快照：log() 会往 LOG_BUF 追加，直接遍历会把刚加的又遍历一遍 → 死循环
        for ln in list(LOG_BUF):
            log(ln)
        log("-" * 100)
        log(err)
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write("\n[ERROR] %s\n%s\n" % (fdt(), err))
        except Exception:
            pass
        sys.exit(1)
