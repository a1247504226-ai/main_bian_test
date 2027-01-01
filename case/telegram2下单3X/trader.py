#!/usr/bin/env python3
"""
TG 频道自动跟单主程序

链路：Telegram 消息 → 解析 → 开仓（挂 7% 兜底）→ 收到止盈止损 → amend

用法：
  python trader.py                        # 实时监听（需要 api_id/api_hash）
  python trader.py --replay 文件.txt       # 回放历史消息，验证解析和下单逻辑
  python trader.py --replay 文件.txt --limit 100 --delay 0.2

安全：
  默认 dry_run，只打印不下单。确认无误后在 config.yaml 改 dry_run: false
"""
import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime
from typing import Dict, Optional

import health
import signal_parser as sp
from binance_futures import BinanceFutures
from config import Config, load_config
from executor import Executor, Signal
from mailer import BalanceWatcher, Mailer
from notify import TelegramNotifier
from risk import RiskLimits, RiskManager

LOG_FMT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
log = logging.getLogger("trader")

# 构建标识：启动横幅 + 日志都会打，用来确认「这台机器跑的是哪一版」
# （2026-11-23 排查「推送TP1但没日志」时吃过亏：另一台机器跑的是旧副本，无从判断）
BUILD = "2026-12-18.7"


def setup_logging(cfg: Config, verbose=False):
    os.makedirs(cfg.log_dir, exist_ok=True)
    logfile = os.path.join(cfg.log_dir, "trader.log")

    # 每天 0 点切一个新文件，保留 14 天，自动压缩
    from logging.handlers import TimedRotatingFileHandler
    fh = TimedRotatingFileHandler(
        logfile, when="midnight", backupCount=14, encoding="utf-8")
    fh.suffix = "%Y%m%d"
    fh.setFormatter(logging.Formatter(LOG_FMT))

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter(LOG_FMT))

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        handlers=[sh, fh],
        force=True,
    )

    # 降噪：这些第三方库的警告对交易没意义，只在出错时才要
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    logging.getLogger("telethon").setLevel(logging.ERROR)      # 屏蔽断线重连的 WARNING
    logging.getLogger("telethon.network").setLevel(logging.ERROR)
    logging.getLogger("asyncio").setLevel(logging.ERROR)


def build(cfg: Config, offline: bool = False, replay_state: bool = False):
    # 回放/取历史时把 state 重定向到独立目录，绝不污染实盘状态。
    # 以前回放写 state/dry_positions.json，真实进程启动后读到虚拟持仓，
    # 误报「开仓 10 分钟未收到止盈止损」「已了结清 pending」等告警。
    if replay_state:
        # 2026-12-01：回放永远重定向到独立目录，不能靠 `state_dir == "state"`
        # 字面量判断——用户按部署手册把 state_dir 改成绝对路径后，
        # --replay 就不再隔离，虚拟持仓/统计会直接写进实盘 state 目录。
        import copy
        cfg = copy.copy(cfg)
        _sd = (cfg.state_dir or "state").rstrip("/\\")
        cfg.state_dir = _sd + "_replay"
    client = BinanceFutures(cfg.active_api_key, cfg.active_api_secret,
                            testnet=cfg.testnet, offline=offline)
    limits = RiskLimits(
        max_leverage=cfg.max_leverage,
        max_position_pct=cfg.max_position_pct,
        max_margin_pct=cfg.max_margin_pct,
        max_total_margin_pct=cfg.max_total_margin_pct,
        max_open_positions=cfg.max_open_positions,
        max_symbol_exposure_pct=cfg.max_symbol_exposure_pct,
        daily_loss_limit_pct=cfg.daily_loss_limit_pct,
        max_consecutive_losses=cfg.max_consecutive_losses,
        min_order_notional=cfg.min_order_notional,
        allowed_symbols=cfg.allowed_symbols,
    )
    risk = RiskManager(limits, os.path.join(cfg.state_dir, "daily_stats.json"))
    notifier = TelegramNotifier(cfg.tg_token, cfg.tg_chat_id)

    # 邮件通知：余额跨档提醒
    mailer = Mailer(
        server=cfg.smtp_server, port=cfg.smtp_port, user=cfg.smtp_user,
        password=cfg.smtp_password, to=cfg.smtp_to,
        max_retries=cfg.smtp_max_retries,
        tag=(getattr(cfg, "mail_tag", "") or getattr(cfg, "service_name", "")),
    )
    watcher = BalanceWatcher(
        mailer,
        threshold=cfg.balance_alert_threshold,
        step=cfg.balance_alert_step,
        state_file=os.path.join(cfg.state_dir, "balance_alert.json"),
    )

    executor = Executor(client, risk, dry_run=cfg.dry_run, notify=notifier,
                        state_dir=cfg.state_dir, balance_watcher=watcher, mailer=mailer)
    # 2026-12-18：止损上限（亏损侧超过 max_sl_pct% 自动收窄）
    executor.max_sl_pct = float(getattr(cfg, "max_sl_pct", 7.0) or 0)
    # 2026-12-18：开仓滑点上限（当前价偏离信号价超过就拒单）
    executor.max_slip_pct = float(getattr(cfg, "max_slip_pct", 1.0) or 0)
    executor.max_funding_rate_pct = float(getattr(cfg, "max_funding_rate_pct", 0.1) or 0)
    # 时间同步改成「懒同步」：第一次真正发签名请求时才校准，
    # 启动时不再主动连币安。没有信号时程序完全不碰交易所
    return client, risk, executor, notifier


class Trader:
    def __init__(self, cfg: Config, executor: Executor, notifier):
        self.cfg = cfg
        self.ex = executor
        self.notify = notifier
        self.buf = sp.TPSLBuffer(ttl_sec=cfg.tpsl_ttl_sec)
        self.stats = {"msg": 0, "open": 0, "amend": 0, "trail": 0, "close": 0,
                      "ignore": 0, "skip": 0, "fail": 0}
        self._warned: set = set()   # 已告警过的 symbol，避免重复刷屏
        self._warned_half: set = set()    # 「半条止盈止损」告警去重（独立，避免交叉污染）
        self._warned_stale: set = set()  # 「10分钟无真实保护」告警去重
        self._unmanaged_warned: set = set()  # 有仓无 pending 的告警去重（重启遗留裸仓）
        # 同币种开仓冷却：TG 重连重放、消息重复、编辑再解析都可能重复触发开仓
        self._recent_opens: Dict[str, float] = {}
        self.open_cooldown = 30.0
        # 回放专用：虚拟时钟偏移（按消息间隔推进，避免把几天消息压缩成几秒）
        self._vclock_offset = 0.0
        # 回放专用：到 TP3 时模拟交易所止盈单成交、释放仓位槽
        # （实盘由交易所执行 TP 单，这里没有交易所，需要手动模拟）
        self.sim_close = False
        # 最近一条开仓信号的币种和时间（无论是否真的开仓成功），
        # 用来判断「无币种的止盈止损」到底属于哪个仓
        self._last_open_sym: str = ""
        self._last_open_ts: float = 0.0
        # 2026-12-04：无信号提醒基准（任意消息更新）与启动时间兜底
        self._last_any_signal_ts: float = 0.0
        self._start_ts: float = time.time()
        # 开仓后强制下一次巡检对账（配合 1 小时长间隔，避免新仓等太久）
        # 2026-12-09：用计数器而非布尔——查询期间开新仓会 +1，
        # 返回时只需消费「查询前的那一次」，新增的仍保留。
        self._force_reconcile: int = 0
        self._no_signal_alerted: bool = False
        # 当前消息的「发出到处理」秒数（None = 不知道，回放/CLI 场景）
        self._msg_age: Optional[float] = None
        # 消息必须串行处理：Telethon 默认并发投递，
        # 两个信号同时到达会各自读到「开仓前」的持仓快照，双双通过风控 → 超限开仓
        self._lock = asyncio.Lock()

    def _now(self) -> float:
        """当前时间。回放时叠加虚拟偏移，让「30 秒冷却 / 90 秒 TTL」按消息间隔生效，
        而不是把几天消息压缩到几秒内跑完导致冷却误触发。"""
        return time.time() + self._vclock_offset

    # ---------------- 匹配待更新仓位 ----------------
    def _pick_pending(self) -> str:
        """止盈止损消息没带币种名时，只在「恰好一个」待更新仓位时才敢匹配

        多个 pending 时按 FIFO 猜，可能把止损挂到错的币上 ——
        宁可漏掉这条让你手动 amend，也不能改错仓位。
        """
        pending = self.ex.pending.provisional()
        if len(pending) == 1:
            return next(iter(pending))
        if len(pending) > 1:
            log.warning(
                "有 %d 个待更新仓位且消息未带币种名，无法确定归属，已跳过。"
                "请手动执行：python main.py amend --symbol <币种> --tp <价> --sl <价>",
                len(pending))
        return ""

    def _price_fits(self, info: Dict, ev) -> bool:
        """价位是否与这个仓位的入场价匹配（方向 + 距离都合理）。

        方向校验：多单止损必须在 entry 下方、止盈在上方；空单反之。
        价位明显在错误一侧说明是别的币的价位，绝不能挂过去。
        """
        try:
            entry = float(info.get("entry") or 0)
        except (TypeError, ValueError):
            return False
        if entry <= 0 or (ev.sl is None and ev.tp is None):
            return False
        direction = (info.get("direction") or "").lower()
        # 止损移位指令允许把止损放进盈利区（多单滑到 entry 上方 / 空单下方），
        # 但距离校验仍保留：防止把别的币价位串过来（entry=75 收到 SL=800 直接拒）。
        allow_move = bool(getattr(ev, "sl_move", False))
        # 2026-12-03：回放时放宽距离上限。回放的 pending 是历史仓，入场价和
        # 后续 TPSL 消息跨了几小时甚至几天，价格早已变动 —— 严格距离校验会
        # 把真实 TPSL 全拒掉（实测 ch2 回放 578 次「价位与入场价不符」，
        # 仓位全停在兜底保护，回放统计严重失真）。方向校验仍保留。
        _replay = bool(getattr(self, "sim_close", False))
        _sl_hi = 2.0 if _replay else (0.50 if allow_move else 0.25)
        _tp_hi = 3.0 if _replay else 0.60
        if ev.sl is not None:
            d = abs(ev.sl - entry) / entry
            if not (0.001 < d <= _sl_hi):
                return False
            if not allow_move:
                # 首次挂止损：多单 SL 必须在 entry 下方，空单反之
                if direction == "long" and ev.sl >= entry:
                    return False
                if direction == "short" and ev.sl <= entry:
                    return False
        if ev.tp is not None:
            d = abs(ev.tp - entry) / entry
            if not (0.005 < d <= _tp_hi):
                return False
            if direction == "long" and ev.tp <= entry:
                return False
            if direction == "short" and ev.tp >= entry:
                return False
        return True

    def _match_by_price(self, pending: Dict[str, Dict], ev) -> str:
        """无币种的止盈止损：用价位合理性反推归属

        只有当「唯一一个」仓位的入场价能让这组价位落在合理区间时才采用；
        0 个或 2 个以上都合理 → 返回空（不猜）。

        例：BTCUSDT 入场 80000，收到 SL=1.5 → 距入场 99.99%，超出 25% 上限，
            自动排除；若另一个仓位在 1.4 附近，则唯一匹配它。
        """
        ok = [sym for sym, info in pending.items() if self._price_fits(info, ev)]
        if len(ok) == 1:
            log.info("止盈止损无币种，按价位反推归属 %s（唯一合理候选）", ok[0])
            return ok[0]
        if len(ok) > 1:
            log.info("止盈止损无币种，%d 个仓位的价位都合理 %s，无法区分，跳过",
                     len(ok), ok)
        return ""

    def _match_recent_open(self, pending: Dict[str, Dict], ev) -> str:
        """新频道兼容：多仓时优先试「最近开仓」的币，但必须价位方向校验通过。

        新频道「砸鍋賣鐵去炒幣」92% 的价位簇紧跟在对应市价信号之后发出，
        所以「最近成功开仓」是最强归属线索。但仍用 _price_fits 做方向+距离
        校验：若价位明显不匹配（是别的币的），返回空让其它逻辑处理，绝不猜错。
        """
        sym = self._last_open_sym
        if not sym or sym not in pending:
            return ""
        info = pending[sym]
        if not self._price_fits(info, ev):
            log.info("最近开仓 %s 的价位校验不通过，不按时间归属", sym)
            return ""
        log.info("止盈止损无币种，按最近开仓归属 %s（价位方向校验通过）", sym)
        return sym

    @staticmethod
    def _symbol_from_reply(reply_ctx) -> str:
        """2026-12-10：从引用消息上下文提取币名（引用优先，失败返回空）。

        引用原文是频道之前的开仓/信号消息，用 sp.parse 解析最稳；
        parse 失败时用 #币名 正则兜底（繁体/带括号格式 parse 可能不认）。
        """
        if not reply_ctx or not isinstance(reply_ctx, dict):
            return ""
        import re as _re
        import signal_parser as _sp
        for _field in ("ref_text", "quote_text"):
            _t = (reply_ctx.get(_field) or "").strip()
            if not _t:
                continue
            # 2026-12-10：多币名战绩汇总不能猜归属。
            # 例「#CTR 市價空 Tp2拿下 #PRL 市價多 Tp1拿下 #JCT...」是
            # 多个币的战绩播报，sp.parse 只返回第一个 CTR，若恰好持有 CTR
            # 且价位碰巧匹配 → 把别的币的 TP_HIT 移损到 CTR 上。
            _coins = _re.findall(r"#\s*([A-Za-z][A-Za-z0-9]{1,14})", _t)
            _brag = bool(_re.search(
                r"今日止盈|止盈第|Tp\d|TP\d|拿下|上电视|上电视|会员", _t))
            if len(set(_coins)) >= 2 and _brag:
                continue   # 多币战绩，整条跳过，不提供归属
            try:
                _ev = _sp.parse(_t)
                if _ev.symbol:
                    return _ev.symbol
            except Exception:
                pass
            # 正则兜底：#SOL / #SOLUSDT
            _m = _re.search(r"#\s*([A-Za-z][A-Za-z0-9]{1,14})", _t)
            if _m:
                try:
                    _sym = _sp.normalize_symbol(_m.group(1))
                    if _sym:
                        return _sym
                except Exception:
                    pass
            # 2026-12-10：裸币名（频道常写「MEW上線up，現價直接空」不带#）。
            # 只认「币名 + 紧跟方向词」的强模式，避免把普通英文单词当币。
            # 不在白名单里就交给 sp.normalize_symbol 判定（非USDT本位返回空）。
            # 不用 \b：中文紧邻币名时（MEW上線）没有单词边界，会漏。
            # 只认大写开头（真币名强特征）——小写会被 normalize 成
            # THEUSDT/ANDUSDT 这类假币，宁可提不到也不提错。
            _bare = _re.search(
                r"([A-Z][A-Z0-9]{2,14})[^。！\n]{0,20}?"
                r"(?:现价|現價|市价|市價)[^。！\n]{0,6}?(多|空)",
                _t)
            if _bare:
                try:
                    _sym = _sp.normalize_symbol(_bare.group(1))
                    if _sym:
                        return _sym
                except Exception:
                    pass
        return ""

    # ---------------- 消息处理 ----------------
    async def on_message(self, text: str, msg_id: int, from_edit: bool = False,
                         msg_dt=None, reply_ctx=None):
        async with self._lock:      # 串行化，杜绝并发下单
            self.stats["msg"] += 1
            # 2026-12-10：引用消息【观测层】——只记录最近一条引用上下文，
            # 暂不参与任何归属/下单判断。跑几天确认频道是否真带引用再接入。
            if reply_ctx:
                self._last_reply_ctx = reply_ctx
                self._reply_ctx_count = getattr(self, "_reply_ctx_count", 0) + 1
            # 2026-12-04：任意频道消息都算「有信号」，重置无信号提醒基准
            self._last_any_signal_ts = time.time()
            self._no_signal_alerted = False
            # 消息发出时间 → 「断线补发的旧信号」判断依据（见 _handle_open）。
            # msg_dt 是 Telethon 给的 UTC datetime；回放/CLI 没有，保持 None。
            self._msg_age = None
            if msg_dt is not None:
                try:
                    from datetime import datetime, timezone
                    if msg_dt.tzinfo is None:
                        msg_dt = msg_dt.replace(tzinfo=timezone.utc)
                    self._msg_age = (datetime.now(timezone.utc) - msg_dt).total_seconds()
                    # 2026-12-08：用币安服务器时间偏移校正本机墙钟——本机
                    # 快/慢十几分钟时会把正常信号误判过期（或不判过期）。
                    # 负 age（消息来自「未来」）clamp 到 0，避免时效保护被绕过。
                    _off = getattr(getattr(self.ex, "c", None),
                                   "_time_offset", 0) or 0
                    # _time_offset = 币安服务器时间 - 本机时间（毫秒）。
                    # 本机快690秒时 _off=-690000，正确 age = msg_age + (-690)。
                    if _off:
                        self._msg_age += _off / 1000.0
                    if self._msg_age < 0:
                        self._msg_age = 0.0
                except Exception:
                    self._msg_age = None
            ev = sp.parse(text)

            # 2026-12-10：引用优先归属——消息本身没带币名时，从引用的原消息
            # 提取币名补上；下游各 handler 读 ev.symbol 自动受益。
            # 【安全】只在消息无币名时补，不覆盖明确币名；补上后必须由下游
            # _price_fits 校验价位（对不上仍会拒绝），引用错也不会挂错仓。
            # 引用缺失/解析失败 → ev.symbol 仍为空 → 原有猜测逻辑全部兜底。
            if not ev.symbol and reply_ctx and ev.kind in (
                    sp.TPSL, sp.TP_HIT, sp.CLOSE, sp.BREAKEVEN,
                    sp.PROFIT_MOVE):
                _rsym = ""
                try:
                    _rsym = self._symbol_from_reply(reply_ctx)
                except Exception as e:
                    log.debug("引用提取币名失败: %s", e)
                if _rsym:
                    _pending = self.ex.pending.all()
                    # 只在币确实在 pending 里时才用（引用老消息提到已平仓的币
                    # 不能顶替当前仓位的归属）
                    if _rsym in _pending:
                        ev.symbol = _rsym
                        log.info("🔗 #%s 无币名，按引用归属 %s（引用ID=%s，"
                                 "下游仍做价位校验）", msg_id, _rsym,
                                 reply_ctx.get("reply_to_id"))
                    else:
                        log.info("🔗 #%s 引用币 %s 不在当前持仓，忽略引用、"
                                 "走原有归属逻辑", msg_id, _rsym)

            # 每条消息都留一行「解析结果」痕迹（2026-11-23 用户排查「推送TP1但日志没动静」）：
            # 以前解析成 IGNORE 的消息完全不落日志，事后无法判断到底是没收到、
            # 还是收到了没认出来。非 IGNORE 一律记；IGNORE 只在带止盈/TP 关键词时记。
            _brief = (text or "").replace("\n", " ")[:70]
            if ev.kind != sp.IGNORE:
                log.info("📨 #%s %s %s%s | %s", msg_id, ev.kind,
                         ev.symbol or "-",
                         f" L{ev.level}" if ev.level else "", _brief)
            elif any(k in (text or "") for k in
                     ("TP", "tp", "止盈", "止損", "止损", "到達", "到达", "到TP")):
                log.info("📨 #%s IGNORE（含止盈关键词但没识别成信号）| %s",
                         msg_id, _brief)

            if ev.kind == sp.OPEN:
                # 归属标记只在「开仓真正成功」时更新（在 _handle_open 里做）。
                # 不能在这里无条件记：一条被风控拒/保证金不足/排除词跳过的开仓信号
                # 若也写进来，会把真正仓位的无币种止盈止损顶掉——
                # 实盘日志实测：A 开仓成功 → B 开仓失败 → A 的止盈止损被判给 B 而跳过。
                await self._handle_open(ev, from_edit=from_edit)
            elif ev.kind == sp.TPSL:
                await self._handle_tpsl(ev)
            elif ev.kind == sp.TP_HIT:
                await self._handle_tp_hit(ev)
            elif ev.kind == sp.CLOSE:
                await self._handle_close(ev)
            elif ev.kind == sp.BREAKEVEN:
                await self._handle_breakeven(ev)
            elif ev.kind == sp.PROFIT_MOVE:
                # 2026-12-17（用户最终口径）：浮盈类消息（进场浮盈中/翻倍獲利/
                # 接近TP/差一点TP）与保本类一样 → 止损移到 成本+0.5%；
                # TP 到达仍走原阶梯移损（TP_HIT → 对应位置下方，原策略不变）。
                log.info("📈 浮盈类消息 → 成本+0.5%%（同保本移损）%s | %s",
                         ev.symbol or "-", _brief)
                await self._handle_breakeven(ev)
            else:
                self.stats["ignore"] += 1
                log.debug("忽略：%s", text[:50])

    def _current_side(self, sym: str) -> str:
        """当前该币持仓方向（long/short），无持仓返回空字符串"""
        try:
            if self.ex.dry_run:
                for p in self.ex.dry.all():
                    if p.get("symbol") == sym:
                        return (p.get("side") or "").lower()
                return ""
            poss = self.ex.c.get_positions(sym)
            if not poss:
                return ""
            return (poss[0].get("side") or "").lower()
        except Exception as e:
            # 2026-11-24：以前这里没有 return，隐式返回 None（函数签名承诺 str）。
            # 当前调用点都靠 falsy 判断侥幸没崩，但类型是错的，且未来一旦有
            # cur.upper() 之类的调用就会 AttributeError。返回 ""（未知=无仓语义）。
            log.debug("查询 %s 持仓失败: %s", sym, e)
            return ""

    def _open_positions(self):
        """账户当前所有未平仓位（不限币种）

        用户 2026-11-19 定的规则：当天不平仓就不开新仓，隔天不平也不开。
        等价于「只要还有持仓，就不开新仓」—— 不做日内/隔夜区分。
        """
        try:
            if self.ex.dry_run:
                return list(self.ex.dry.all())
            return list(self.ex.c.get_positions())
        except Exception as e:
            # 查不到持仓时保守：当作有仓，宁可漏单不可超仓。
            # 2026-11-25：带上失败原因标记，让上层能区分「真有仓」和「API不可用」，
            # 避免发「有未平仓位，请平仓」这种误导告警（418封禁时账户可能根本没仓）。
            log.warning("查询全部持仓失败，按「有持仓」处理，跳过开新仓: %s", e)
            return [{"symbol": "查询失败", "side": "", "_api_error": str(e)}]

    def _has_open_position(self) -> bool:
        return bool(self._open_positions())

    def _alert_api_unavailable(self, err: str):
        """查询持仓失败（API不可用/418封禁）导致跳过开仓的告警。

        与「确实有仓」分开：文案必须说明是查不到、不是有仓，避免用户去平
        一个不存在的仓。每小时最多一次，避免封禁期间每条信号都发邮件。
        """
        now = self._now()
        _last = getattr(self, "_api_alert_ts", 0.0)
        # 首次（_last=0）必须放行：否则程序启动后第一小时的告警被吞
        if _last > 0 and now - _last < 3600:
            return
        self._api_alert_ts = now
        self.ex._critical(
            "⏸ 币安持仓查询失败，本次开仓已保守跳过" + '\\n' +
            f"   原因：{err}" + '\\n' +
            "   注意：这不是「有未平仓位」——是查不到，账户可能是空的" + '\\n' +
            "   若是 418 IP 封禁，等待解封后自动恢复；期间不要手动下单以免加重封禁",
            key="api_unavailable")
    def _alert_position_block(self, poss):
        """「有仓未平 → 跳过开新仓」的告警：每小时最多一次

        没有这条，账户被一个遗留裸仓锁住时，日志只有 INFO，
        表现就是「一整天一单没开」，没人知道原因。
        """
        now = self._now()
        _last = getattr(self, "_block_alert_ts", 0.0)
        if _last > 0 and now - _last < 3600:   # 首次放行
            return
        self._block_alert_ts = now
        detail = "、".join(
            f"{p.get('symbol')} {(p.get('side') or '').upper()}".strip()
            for p in poss[:5]) or "未知"
        self.ex._critical(
            "⏸ 有未平仓位，已按「不平不开新仓」规则跳过新开仓\n"
            f"   当前持仓：{detail}\n"
            f"   仓位平掉后自动恢复开仓；若是手动遗留的裸仓，"
            f"先执行 python main.py close --symbol <币种>",
            key="skip_haspos")

    async def _handle_open(self, ev: sp.ParsedEvent, from_edit: bool = False):
        sym = ev.symbol

        # 旧信号不追：TG 断线重连会补发停机期间的消息，频道喊单价可能已经
        # 偏离现价几个百分点，照着市价开 = 一开仓就浮亏（严重时直接打穿兜底止损）。
        # 2026-11-26：编辑事件也查时效。以前 from_edit 跳过时效检查，导致
        # 「几小时前的旧开仓消息被编辑（如补标点/补备注）+ 该仓已平」时，
        # 同向忽略因无持仓不触发 → 用几小时前的旧价真开新仓。
        # 编辑若是补充止盈止损，属于 TPSL 事件不走这里；编辑后仍是 OPEN 就
        # 说明是改价位/方向，旧价位更不该追。正常「刚发单几秒内修正」时效够，
        # 不会误伤。
        max_age = getattr(self.cfg, "max_signal_age_sec", 0) or 0
        if (max_age > 0 and self._msg_age is not None
                and self._msg_age > max_age):
            log.warning("跳过 %s %s：信号已发出 %.0f 秒（上限 %d 秒），"
                        "价格可能已远离，不追单%s",
                        sym, ev.direction, self._msg_age, max_age,
                        "（编辑的旧消息）" if from_edit else "")
            self.stats["ignore"] += 1
            return

        if self.cfg.allowed_symbols and sym not in self.cfg.allowed_symbols:
            log.info("跳过 %s（不在白名单）", sym)
            self.stats["skip"] += 1
            return

        # 2026-12-18：简繁统一——所有中文关键词匹配都用归一化文本。
        # 旧版用 ev.raw（繁体原文）匹配配置里的简体词 → 频道写「輕倉/補倉」漏拦。
        # _clean() 会把繁体转简体（輕倉→轻仓、補倉→补仓），配置只需写简体。
        _norm = sp._clean(ev.raw or "")
        # 轻仓信号优先豁免：含 light_keywords（如「轻仓」）的票不跳过，
        # 改用小仓位尝试。轻仓消息常同时带「补仓」（预留补仓位），
        # 所以必须先判轻仓，否则会被 skip_keywords 里的「补仓」误跳。
        light_words = self.cfg.light_keywords or []
        is_light = any(k in _norm for k in light_words)
        # 2026-12-10：频道大量写「1%的仓位去尝试」「仓位：3%」而不写
        # 「轻仓」两字。补正则：只要出现「N%仓位/仓位：N%」就算轻仓。
        if not is_light:
            import re as _re_l
            is_light = bool(_re_l.search(
                r"\d+\s*%[^。！\n]{0,8}仓位|仓位[^。！\n]{0,8}\d+\s*%",
                _norm))
        # 2026-12-22（用户口径）：开仓信号里带「补仓/補倉」的也按轻仓 10% 开，
        # 不按常规 49%（用户说「不取一半」）。频道常在开仓方向后附
        # 「预留好补仓位/留好补仓位」——这类信号既然要开，就用小仓位试探。
        # 注意：只在 OPEN 信号里判；独立的「补仓：价格」走 TPSL，不进这里。
        if not is_light and ev.kind == sp.OPEN:
            is_light = any(k in _norm for k in ("补仓", "補倉"))

        # 含「补仓」等非轻仓排除词的票跳过：需要人工判断补仓时机，自动化跟不了。
        # 2026-12-22 修复：开仓信号里「预留好补仓位/留好补仓位」是【备注】，
        # 不是补仓指令——频道习惯在开仓方向后附这句。历史 79 条这类信号里
        # 52 条是正常仓位单，被「补仓」排除词误跳（今早 HOME 空单就漏了）。
        # 真正的补仓指令是独立消息「补仓：0.683」，走 TPSL 事件、不进这里，
        # 所以这里只对「开仓信号」豁免补仓词，其余排除词照常拦。
        if not is_light and self.cfg.skip_keywords:
            _skip_kw = [k for k in self.cfg.skip_keywords
                        if not (k in ("补仓", "補倉") and ev.kind == sp.OPEN)]
            hit = [k for k in _skip_kw if k in _norm]
            if hit:
                log.info("跳过 %s（信号含排除词 %s）：%s",
                         sym, hit, ev.raw[:60].replace("\n", " "))
                self.stats["ignore"] += 1
                return

        # 挂单（限价）信号：skip_limit_orders=true 跳过（旧口径）；
        # false = 限价跟单（2027-01-01 用户确认）：挂 LIMIT 单等成交，
        # 成交检测/超时撤单在 housekeeping，平仓信号撤单在 _handle_close。
        # 解析器已保证 is_limit 事件带挂单价（entry）；缺价（如「现价或
        # 挂单」二选一消息）按旧口径跳过，不猜。
        if ev.is_limit:
            if self.cfg.skip_limit_orders:
                log.info("跳过 %s（挂单信号，市价开会偏离进场区间）：%s",
                         sym, ev.raw[:60].replace("\n", " "))
                self.stats["ignore"] += 1
                return
            if not ev.entry or not ev.direction:
                log.info("跳过 %s（挂单信号缺挂单价/方向）：%s",
                         sym, ev.raw[:60].replace("\n", " "))
                self.stats["ignore"] += 1
                return
            return await self._place_limit_signal(ev, is_light)

        # 有仓未平就不开新仓（用户 2026-11-19 定稿：当天/隔天都一样）
        # 2026-12-01：编辑成反方向 = 频道明确要反手，必须豁免这条规则，
        # 否则下面的「编辑反手」分支永远走不到（死代码）。
        _edit_reverse = (from_edit and self._current_side(sym)
                         and ev.direction
                         and self._current_side(sym) != ev.direction)
        # 2026-12-07：同币【反向】信号也要豁免 skip_new 拦截，否则有仓时
        # 一律在下面 return，永远走不到 allow_reverse 分支 → allow_reverse
        # 配置形同虚设、频道转向时 bot 从不反手（只跳过）。
        # 注意只豁免「同一币种的反向」，其他币新开仓仍按 skip_new 规则拦。
        _cur_sym_side = self._current_side(sym)
        _reverse_signal = bool(_cur_sym_side and ev.direction
                               and _cur_sym_side != ev.direction)
        if (getattr(self.cfg, "skip_new_if_position_open", False)
                and not _edit_reverse and not _reverse_signal):
            poss = self._open_positions()
            if poss:
                api_err = next((p.get("_api_error") for p in poss
                                if p.get("_api_error")), "")
                if api_err:
                    # API 不可用（如 418 IP 封禁）：开仓仍保守跳过，但告警必须准确——
                    # 不能再发「有未平仓位请平仓」（账户可能是空的）。
                    log.info("跳过 %s：无法查询持仓（%s），保守不开新仓", sym, api_err)
                    self.stats["ignore"] += 1
                    self._alert_api_unavailable(api_err)
                    return
                log.info("跳过 %s：账户仍有 %d 个未平仓位（%s），按「不平不开新仓」规则不下单",
                         sym, len(poss),
                         "、".join(str(p.get("symbol")) for p in poss[:5]))
                self.stats["ignore"] += 1
                self._alert_position_block(poss)
                return

        cur = self._current_side(sym)

        # 同一条消息被编辑成同方向 = 频道只是补了备注/改了标点，绝不能重复开仓
        if from_edit and cur and cur == ev.direction:
            log.info("编辑后仍是同向开仓 %s %s，忽略（防重复下单）", sym, ev.direction)
            self.stats["ignore"] += 1
            return

        # 方向冲突处理
        if cur and ev.direction and cur != ev.direction:
            if from_edit:
                # 编辑成反方向 = 频道明确修正，直接反手（不受 allow_reverse 限制）
                log.info("🔄 信号被编辑，方向反转 %s：%s → %s，执行反手",
                         sym, cur.upper(), ev.direction.upper())
                if self.notify:
                    self.notify(f"🔄 {sym} 信号被编辑\n"
                                f"   {cur.upper()} → {ev.direction.upper()}，正在反手")
                cr = await asyncio.to_thread(self.ex.close, sym, "edit-reverse")
                if not cr.ok:
                    log.error("编辑反手平仓失败 %s: %s", sym, cr.error)
                    self.stats["fail"] += 1
                    return
                # 反手成功后清掉旧仓的开仓冷却，否则下面的 30 秒检查
                # 会把「刚平掉旧仓、马上开新仓」误判成重复下单而拦掉 → 踏空
                self._recent_opens.pop(sym, None)
            elif not self.cfg.allow_reverse:
                msg = (f"⚠️ {sym} 反向信号已跳过\n"
                       f"   当前持有 {cur.upper()}，新信号 {ev.direction.upper()}\n"
                       f"   要自动反手，把 config.yaml 的 allow_reverse 改成 true")
                log.warning(msg.replace("\n", " | "))
                if self.notify:
                    self.notify(msg)
                self.stats["ignore"] += 1
                return
            else:
                log.info("🔄 %s 反向信号：先平 %s 再开 %s", sym, cur, ev.direction)
                cr = await asyncio.to_thread(self.ex.close, sym, "reverse")
                if not cr.ok:
                    log.error("反手平仓失败 %s: %s", sym, cr.error)
                    self.stats["fail"] += 1
                    return
                # 同上：反手开新仓前必须清除旧仓的冷却记录
                self._recent_opens.pop(sym, None)

        # 同一币种 30 秒内只开一次：
        # TG 断线重连会重放最近的 update，同一条信号可能被投递两次。
        # 编辑来的信号不检查冷却（它是同一条消息的修正，不是重复投递）
        if not from_edit:
            now = self._now()
            last = self._recent_opens.get(sym, 0.0)
            if now - last < self.open_cooldown:
                log.info("跳过 %s %s：%.0f 秒前刚开过仓（防重复下单）",
                         sym, ev.direction, now - last)
                self.stats["ignore"] += 1
                return

        log.info("📥 开仓信号 %s %s%s%s%s", sym, ev.direction,
                 "（来自消息编辑）" if from_edit else "",
                 " 🟡轻仓小仓位" if is_light else "",
                 f" [{ev.note}]" if ev.note and "裸币名" in ev.note else "")

        # 2026-11-26：RSI(14, 4h) 极端行情过滤。
        # 规则：RSI>90 或 <10 不做任何方向；>80 不做空；<20 不做多。
        # 2026-12-31：四个阈值改为配置项（rsi_extreme_hi / rsi_extreme_lo /
        # rsi_overbought / rsi_oversold），默认值就是上面这组；填 0 关掉对应那条。
        # RSI 查询失败(None) → 放行（它只是补充过滤，不能因它丢单）。
        # offline/回放不查（避免刷权重）。
        if not getattr(self.ex.c, "offline", False):
            try:
                rsi = await asyncio.to_thread(self.ex.c.get_rsi, sym, 14, "4h")
            except Exception as e:
                rsi = None
                log.debug("%s RSI 查询异常: %s", sym, e)
            if rsi is not None:
                _rsi_hi = float(getattr(self.cfg, "rsi_extreme_hi", 90.0) or 0)
                _rsi_lo = float(getattr(self.cfg, "rsi_extreme_lo", 10.0) or 0)
                _rsi_ob = float(getattr(self.cfg, "rsi_overbought", 80.0) or 0)
                _rsi_os = float(getattr(self.cfg, "rsi_oversold", 20.0) or 0)
                blocked = ""
                if ((_rsi_hi > 0 and rsi > _rsi_hi)
                        or (_rsi_lo > 0 and rsi < _rsi_lo)):
                    blocked = f"RSI {rsi:.1f} 极端超买/超卖"
                elif _rsi_ob > 0 and rsi > _rsi_ob and ev.direction == "short":
                    blocked = f"RSI {rsi:.1f} >{_rsi_ob:g} 不做空"
                elif _rsi_os > 0 and rsi < _rsi_os and ev.direction == "long":
                    blocked = f"RSI {rsi:.1f} <{_rsi_os:g} 不做多"
                if blocked:
                    log.info("跳过 %s %s：%s", sym, ev.direction, blocked)
                    self.stats["ignore"] += 1
                    return
                log.info("%s RSI(4h) %.1f，通过过滤", sym, rsi)
        # 轻仓单：用 light_* 覆盖杠杆/保证金，其余（止盈止损、入场位、tp_all、
        # 兜底百分比）完全照常。常规单仍用 config 的 leverage/margin_pct。
        use_lev = self.cfg.light_leverage if is_light else self.cfg.leverage
        use_margin = self.cfg.light_margin_pct if is_light else self.cfg.margin_pct
        if is_light:
            log.info("%s 轻仓模式：%dx 杠杆 / %.0f%% 保证金（常规 %dx / %.0f%%）",
                     sym, use_lev, use_margin * 100,
                     self.cfg.leverage, self.cfg.margin_pct * 100)
        sig = Signal(
            symbol=sym,
            direction=ev.direction,
            entry=ev.entry,
            tp1=ev.tp,
            sl=ev.sl,
            tp_all=list(ev.tp_all or []),
            leverage=use_lev,
            margin_pct=use_margin,
            light=bool(is_light),
            # 2026-12-08：秒级时间戳不够——同一秒内两条同价同向信号会生成
            # 相同 coid（seed 不含 entry），第二笔被币安 -4116 当重复拒掉 →
            # 漏开仓。加毫秒+随机后缀，保证同秒不同信号 ID 唯一。
            signal_id=(f"tg-{int(time.time() * 1000)}-"
                       f"{os.urandom(2).hex()}"),
            provisional_sl_pct=self.cfg.provisional_sl_pct,
            provisional_tp_pct=self.cfg.provisional_tp_pct,
        )
        # 执行器是同步的（requests），丢到线程池避免阻塞事件循环
        r = await asyncio.to_thread(self.ex.open, sig)
        if r.ok:
            self.stats["open"] += 1
            self._recent_opens[sym] = self._now()   # 只有开成功才进冷却
            # 归属标记只在真正开仓成功时更新：后续无币种的止盈止损靠它确认归属。
            # 失败/跳过的信号不写，否则会把已有仓位的止盈止损顶掉（实盘 bug）。
            self._last_open_sym = sym
            self._last_open_ts = self._now()
            # 2026-12-08：对账间隔改为 1 小时后，新仓最坏要等 1 小时才第一次
            # 对账确认。开仓成功后置标志，让下一轮巡检验立即对账一次
            # （确认仓位真在、保护单真挂上），之后回到 1 小时间隔。
            self._force_reconcile += 1
        else:
            self.stats["fail"] += 1
            log.error("开仓失败 %s %s: %s", sym, ev.direction, r.error)
            # 2026-12-09：保证金不足/持仓已满这类「需要用户手动处理」的
            # 失败，必须发邮件（原来只记日志，TG没配=完全静默）。
            # 普通失败（信号无效/价位不合理）不发，避免刷屏。
            _fail = str(getattr(r, "error", "") or "")
            # 「持仓数已达上限」已由 executor 的 RiskRejected 分支发过
            # （key=max_positions_reached），这里不再重复发，否则用户收两封。
            if "可用保证金不足" in _fail:
                self.ex._critical(
                    f"⛔ 开仓被跳过（资金/仓位已满）{sym} {ev.direction}\n"
                    f"   {_fail}\n"
                    f"   若要继续跟单，请先手动平掉一个仓位或补充保证金："
                    f"python main.py positions",
                    key="open_blocked_by_funds")

    @staticmethod
    def _permanent_amend_err(err) -> bool:
        """2026-12-08：判断改单错误是否为「重试必然失败」的业务性错误。
        -4509 TIF 不支持 closePosition TP、-1121 无效symbol、-4131 杠杆
        等，重试只是白烧权重（每次 242），必须直接放弃并告警。
        """
        e = str(err or "")
        return any(k in e for k in ("-4509", "-1121", "-4131", "-4164"))

    async def _handle_tpsl(self, ev: sp.ParsedEvent):
        # 2026-12-03：断线补发的旧 TPSL 会把现仓止损改成过期价位，拦掉。
        _ma = getattr(self.cfg, "max_signal_age_sec", 0) or 0
        if _ma > 0 and self._msg_age is not None and self._msg_age > _ma:
            log.warning("跳过 %s 止盈止损：已发出 %.0f 秒（上限 %d 秒），旧价位不追",
                        ev.symbol or "-", self._msg_age, _ma)
            self.stats["ignore"] += 1
            return
        # 消息里带了币种名就精确匹配；没带才按 FIFO 分配给最早的待更新仓位
        pending = self.ex.pending.all()
        if ev.symbol:
            if ev.symbol not in pending:
                # 明确指定了币种但没这个待更新仓位 → 忽略，
                # 绝不能退化成 FIFO 去改别的仓（会把止损挂到错的币上）
                log.info("止盈止损指定 %s 但没有待更新仓位，忽略", ev.symbol)
                self.stats["ignore"] += 1
                return
            # 用户 2026-11-19 复盘发现的 bug：带币种的 TPSL 以前直接采用，
            # 不过价位校验。历史回放里 BREV@0.10089 收到 TP 0.633 / SL 0.5042
            # （频道把别的币价位簇写在同一条消息里），错误 amend 覆盖兜底保护，
            # 止损挂到 5 倍远的位置 = 实质裸仓，且有仓未平规则会锁死账户。
            # 带币种也要校验方向/距离，不通过宁可保留 7%/5% 兜底。
            if not self._price_fits(pending.get(ev.symbol) or {}, ev):
                log.warning("止盈止损指定 %s，但价位与入场价不匹配"
                            "（tp=%s sl=%s），拒绝 amend，保留兜底保护",
                            ev.symbol, ev.tp, ev.sl)
                self.ex._critical(
                    f"⚠️ {ev.symbol} 的止盈止损价位与入场价不符"
                    f"（TP {ev.tp} / SL {ev.sl}），已拒绝改单，"
                    f"当前仍是 7%/5% 兜底保护。请手动确认价位。",
                    key=f"tpsl_badprice_{ev.symbol}")
                self.stats["ignore"] += 1
                return
            target = ev.symbol
        else:
            target = self._pick_pending()
            if not target:
                # 多仓优先试「最近成功开仓」的币（价位校验通过才认），
                # 再退回按价位反推。ch1 以前只有价位反推，两仓时几乎全跳过。
                target = self._match_recent_open(pending, ev)
                if not target:
                    target = self._match_by_price(pending, ev)
            elif target:
                # 单一候选：仍用「最近一条开仓信号」交叉验证。
                # 如果最近的开仓信号不是这个 pending 的币（说明中间有被跳过/失败的信号），
                # 绝不能猜 —— 猜错会把 A 币的止损挂到 B 币上
                # 单一候选也**必须**过价位校验（2026-11-20 复盘）：
                # 以前只在「最近开仓 ≠ target」时校验，最近开仓恰好是自己
                # 就跳过 → 别的币的错价位直接覆盖兜底保护。
                price_ok = self._price_fits(pending.get(target) or {}, ev)
                if not price_ok:
                    log.warning("止盈止损价位与 %s 的入场价不匹配（tp=%s sl=%s），"
                                "拒绝 amend，保留兜底保护",
                                target, ev.tp, ev.sl)
                    # 固定 key：同一币连续收到多个别的币的错价位时，
                    # 告警只发一次，不刷屏（日志仍每次都记）
                    self.ex._critical(
                        f"⚠️ {target} 收到无币种止盈止损，价位与入场价不符"
                        f"（最近一次 TP {ev.tp} / SL {ev.sl}），已拒绝改单，"
                        f"当前仍是 7%/5% 兜底保护。请手动确认价位。",
                        key=f"tpsl_badprice_{target}")
                    self.stats["ignore"] += 1
                    return
                if self._last_open_sym and self._last_open_sym != target:
                    log.info("%s 与最近开仓 %s 不同，但价位校验通过，采用",
                             target, self._last_open_sym)
                # 2026-12-07：同步 ch2 —— 时间衰减只在「价位也没法确认」时
                # 才生效。频道会把同一批信号的价位簇延迟发出（人工整理），
                # 价位已对上却被 300 秒规则挡掉属于漏单（实测 ch1 丢 91%）。
                if not price_ok:
                    gap = self._now() - self._last_open_ts
                    if self._last_open_ts > 0 and gap > 300:
                        log.warning("止盈止损无币种，距最近开仓信号已 %.0f 秒，"
                                    "无法确认归属，跳过", gap)
                        self.stats["ignore"] += 1
                        return
            if not target and len(pending) > 1:
                log.warning("有 %d 个待更新仓位且消息未带币种名，价位也无法唯一匹配，"
                            "已跳过。请手动执行：python main.py amend --symbol <币种> "
                            "--tp <价> --sl <价>", len(pending))
                self.ex._critical(
                    f"⚠️ 收到无币种止盈止损，但有 {len(pending)} 个待更新仓位，"
                    f"价位无法唯一匹配，已跳过\n"
                    f"   请手动执行：python main.py amend --symbol <币种> --tp <价> --sl <价>",
                    key="tpsl_ambiguous")
                self.stats["ignore"] += 1
                return
        if not target:
            log.info("收到止盈止损但无待更新仓位，忽略：tp=%s sl=%s", ev.tp, ev.sl)
            self.stats["ignore"] += 1
            return

        done = self.buf.feed(ev, target, self._now())
        if not done:
            # 频道经常把止损单独发一条（「止損：0.173」），压根不给止盈。
            # 只缓存等另一半的话永远等不到 —— 止损会一直停在兜底位置
            # （历史 1 万条里有 48 条这种单发止损）。这里把缺的一边用
            # 「当前已挂的价位」补齐后立即改单，等价于只动这一边。
            done = self._fill_one_sided(ev, target)
        if not done:
            log.info("已缓存 %s 的部分止盈止损（tp=%s sl=%s），等另一半",
                     target, ev.tp, ev.sl)
            self.stats["skip"] += 1     # 只收到一半，缓存等另一半（非最终动作）
            return

        # 价位去重：频道常把同一组止盈止损连发/连续编辑多次（改标点、补备注），
        # 每次都 amend 一次 ≈ 14 权重，连改三次就白烧 40+ 权重，容易触发 418。
        _cur = self.ex.pending.get(target) or {}
        _same_tp = ((done["tp"] is None and _cur.get("tp") is None)
                    or (done["tp"] is not None and _cur.get("tp") is not None
                        and abs(float(done["tp"]) - float(_cur["tp"])) < 1e-9))
        _same_sl = ((done["sl"] is None and _cur.get("sl") is None)
                    or (done["sl"] is not None and _cur.get("sl") is not None
                        and abs(float(done["sl"]) - float(_cur["sl"])) < 1e-9))
        if _same_tp and _same_sl and _cur.get("status") == "protected":
            log.info("%s 止盈止损与当前挂单一致（TP %s / SL %s），跳过重复改单",
                     target, done["tp"], done["sl"])
            self.stats["skip"] += 1
            return

        log.info("🔧 止盈止损齐了 %s → TP %s / SL %s%s", target,
                 done["tp"], done["sl"], "（单边更新）" if done.get("one_sided") else "")
        try:
            r = await asyncio.to_thread(
                self.ex.amend_protection, target,
                done["tp"], done["sl"], done.get("tp_all") or [],
                done.get("relaxed", False))
        except Exception as e:
            # amend 内部抛异常（网络/币安错误）时，这条止盈止损不能丢：
            # 放回缓存让巡检重试，否则仓位会一直停在旧保护上
            log.exception("%s 止盈止损改单异常: %s", target, e)
            self.stats["fail"] += 1
            self.buf.restore(target, done["tp"], done["sl"], done.get("tp_all"),
                             relaxed=done.get("relaxed", False))
            self.ex._critical(
                f"⚠️ {target} 止盈止损改单异常：{e}\n"
                f"   已放回重试队列，当前仍是旧保护",
                key=f"amend_err_{target}")
            return
        if r.ok:
            self.stats["amend"] += 1
        else:
            self.stats["fail"] += 1
            # 只有「临时性」失败才重试（网络抖动、限频、撤单未确认）。
            # 永久性失败（无持仓、价位不合理、币种不存在）重试 4 次也只是白烧权重：
            # 每次 amend ≈ 14 权重，几十个这种符号同时重试就能把 2400/分钟打爆
            permanent = any(k in (r.error or "") for k in (
                "无持仓", "不合理", "不存在", "超出", "太近", "太远",
                "写错", "未成交", "取整", "缺少止损价"))
            if permanent:
                log.warning("%s 止盈止损改单失败（不可重试）：%s，已放弃",
                            target, r.error)
                self.ex._critical(
                    f"⚠️ {target} 止盈止损改单被拒\n   {r.error}\n"
                    f"   当前仍是兜底保护，请手动检查",
                    key=f"amend_reject_{target}")
            else:
                # 临时失败：放回缓存由巡检重试，否则频道不重发就永远卡在兜底止损上
                self.buf.restore(target, done["tp"], done["sl"],
                                 done.get("tp_all"),
                                 relaxed=done.get("relaxed", False))

    def _fill_one_sided(self, ev: sp.ParsedEvent, target: str):
        """只收到止盈或只收到止损时，用「当前已挂的价位」补齐另一边

        频道的「止損：0.173」是独立一条消息，没有配套止盈。
        如果傻等另一半，这条止损永远不会生效（仓位一直用兜底止损）。
        补齐后走正常 amend 流程：撤旧单 → 重挂 SL+TP，没给的那边保持原值。

        返回 None 表示不处理（两边都缺、或价位与现值相同），交回缓存等另一半。
        """
        if (ev.tp is None) == (ev.sl is None):
            return None                      # 两边都有 / 两边都没有 → 不归这里管
        info = self.ex.pending.get(target) or {}
        if not info:
            return None
        cur_tp = info.get("tp") or info.get("provisional_tp")
        cur_sl = info.get("sl") or info.get("provisional_sl")
        new_tp = ev.tp if ev.tp is not None else cur_tp
        new_sl = ev.sl if ev.sl is not None else cur_sl
        if not (new_tp and new_sl):
            return None

        # 与现值完全相同 → 不必白烧一次撤单+重挂
        if ev.sl is not None and cur_sl and abs(ev.sl - float(cur_sl)) < 1e-12:
            log.info("%s 单发止损 %.8g 与当前一致，跳过改单", target, ev.sl)
            return None
        if ev.tp is not None and cur_tp and abs(ev.tp - float(cur_tp)) < 1e-12:
            log.info("%s 单发止盈 %.8g 与当前一致，跳过改单", target, ev.tp)
            return None

        # 止损已移到盈利区（多单在入场上方 / 空单在下方）时，
        # 严格校验「止损必须在入场价外侧」会误拒 → 走 relaxed（移动止损）通道
        entry = float(info.get("entry") or 0)
        direction = (info.get("direction") or "").lower()
        relaxed = bool(ev.sl is not None and entry > 0 and (
            (direction == "long" and ev.sl > entry) or
            (direction == "short" and ev.sl < entry)))

        self.buf.drop(target)                # 清掉可能残留的半条，避免和新价位拼错
        return {"tp": new_tp, "sl": new_sl,
                "tp_all": info.get("tp_all") or list(ev.tp_all or []),
                "relaxed": relaxed, "one_sided": True}

    @staticmethod
    def _sl_fallback_chain(level: int, tp_all: list, entry: float,
                           direction: str):
        """止损回退价链（2026-12-01 用户明确规则，★别改顺序）：

        到达 TP{N} → 止损挂该目标价外侧 0.5%；挂不上(-2021)
        → 同档放宽 1% → 1.5% → 退到 TP{N-1} 各试 0.5%/1%/1.5%
        → 继续退 TP1 → 最后才成本保本。

        做空：止损挂目标价【上方】（BUY STOP，价格反弹侧），保本=成本下方；
        做多：止损挂目标价【下方】（SELL STOP，价格回落侧），保本=成本上方。
        """
        out = []
        seen = set()
        short = (direction == "short")
        word = "上" if short else "下"   # 空单止损在目标价上方，多单在下方
        def add(label, price):
            if price and price > 0:
                key = round(float(price), 12)
                if key not in seen:
                    seen.add(key)
                    out.append((label, float(price)))
        lv = min(level, len(tp_all))
        # 从当前档位逐级退到 TP1，每档都试 0.5% → 1% → 1.5%
        for cur in range(lv, 0, -1):
            t = tp_all[cur - 1]
            for pct in (0.005, 0.01, 0.015):
                add(f"TP{cur}{word}{int(pct*1000)/10:g}%",
                    t * (1 + pct) if short else t * (1 - pct))
        # 最后保本：空单成本下方0.5%，多单成本上方0.5%
        if entry and entry > 0:
            add("成本", entry * (0.995 if short else 1.005))
        return out

    async def _handle_tp_hit(self, ev: sp.ParsedEvent):
        """阶梯移动止损 + 末档追踪止盈（用户 2026-11-22 定稿）

        - 到 TP1 / TP2：止损移到该目标外侧 0.5%，止盈仍挂 TP3，继续持有
        - 到最后一档（TP3；只有 1 档时就是它）：
            · 止损移到该目标外侧 0.5%
            · **止盈价再往趋势方向上移 1%**（多单 ×1.01 / 空单 ×0.99），
              避免大趋势起来后过早下车；tp_all 末档同步更新，
              下次同档到达可继续上移（追踪止盈）
        """
        sym = ev.symbol
        if not sym:
            # 以前这里什么都不记，用户看到频道喊「到达TP1」但日志一片空白。
            # 但频道里「這個位置可以作為第一止盈對待」这类讨论占 1/4，
            # 全部 INFO 会把日志刷满 → 只有带「完成语义」的才提到 INFO，
            # 纯讨论留 DEBUG（不移动任何仓位，只计数）
            _raw = ev.raw or ""
            _norm_hit = sp._clean(_raw)
            _real = any(k in _norm_hit for k in
                        ("拿下", "觸發", "触发", "到達", "到达", "抵達", "抵达",
                         "止盈了", "落袋", "\u2705"))
            _brief = _raw[:60].replace("\n", " ")
            if _real:
                log.info("📈 收到 TP%d 到达通知，但消息里没带币种（原文：%s）—— "
                         "无法确定是哪个仓，本次不移动止损", ev.level, _brief)
            else:
                log.debug("TP%d 讨论性消息，无币种，忽略：%s", ev.level, _brief)
            self.stats["skip"] += 1
            return
        log.info("📈 收到 TP%d 到达通知：%s", ev.level, sym)

        # 旧通知不追：断线重连时 TG 会补发停机期间的「第一止盈拿下」，
        # 若这期间我们已经反手开了新仓，拿旧 TP 去移损等于给新仓挂错止损
        max_age = getattr(self.cfg, "max_signal_age_sec", 0) or 0
        if max_age > 0 and self._msg_age is not None and self._msg_age > max_age:
            log.warning("跳过 %s TP%d 移动止损：通知已发出 %.0f 秒（上限 %d 秒），"
                        "价格可能已远离，保留当前止损",
                        sym, ev.level, self._msg_age, max_age)
            self.stats["skip"] += 1
            return
        info = self.ex.pending.get(sym)
        if not info:
            log.info("%s 收到 TP%d 通知，但本地没有该币的持仓记录（没持仓/已平），忽略",
                     sym, ev.level)
            self.stats["skip"] += 1
            return
        # 2026-12-31：缺 status 的历史记录按 provisional 算（PendingStore
        # 的 provisional()/stale() 本来就是这么判的），避免旧落盘记录和
        # dry-run 记录被判成「状态不支持」静默跳过。
        if info.get("status", "provisional") != "protected":
            # 2026-12-03：有仓但仍是兜底保护（频道从没给过真实 TPSL，或分条发
            # 没匹配上）。旧版只告警跳过 → 频道喊到 TP1 了仓位还在 7%/5% 兜底，
            # 只能等用户手动，实盘 RIVER 就是这样。改为和「tp_all 为空」一致：
            # 按合约现价移损锁利（做多下方/做空上方 0.5/1/1.5%），不再干等。
            log.warning("%s 收到 TP%d 通知，但仍是兜底保护，改用合约现价移损",
                        sym, ev.level)
            # 2026-12-31：先执行再告警。旧版在 _handle_profit_move 之前就发
            # 「已自动按现价移损锁利」，移损被跳过/失败时告警仍在撒谎，
            # 用户会以为仓位已经锁利。现在按实际结果分两条文案。
            _before_sl = float(info.get("sl") or info.get("provisional_sl") or 0)
            _before_st = info.get("status", "provisional")
            try:
                await self._handle_profit_move(ev)
            except Exception as e:
                log.warning("%s 兜底仓移损异常: %s", sym, e)
            _now = self.ex.pending.get(sym) or {}
            _after_sl = float(_now.get("sl") or _now.get("provisional_sl") or 0)
            _moved = (_after_sl != _before_sl
                      or _now.get("status", "provisional") != _before_st)
            if _moved:
                self.ex._critical(
                    f"⚠️ {sym} 频道喊到 TP{ev.level}，但本仓仍是 7%/5% 兜底保护"
                    f"（真实止盈止损没挂上）" + chr(10)
                    + f"   已自动按现价移损锁利（止损 {_before_sl:.6g} → {_after_sl:.6g}）；"
                      f"请抽空检查仓位是否要手动处理",
                    key=f"tp_hit_unprotected_{sym}")
            else:
                self.ex._critical(
                    f"⚠️ {sym} 频道喊到 TP{ev.level}，本仓仍是 7%/5% 兜底保护，"
                    f"且自动移损【未生效】（止损仍为 {_after_sl:.6g}）" + chr(10)
                    + f"   请立即手动检查并处理仓位（止损可能仍在 5% 兜底位）",
                    key=f"tp_hit_unprotected_fail_{sym}")
            return

        tp_all = info.get("tp_all") or []
        if not tp_all:
            # 2026-12-02：频道喊了 TP 但我们没存目标价清单（没给过价位）。
            # 以前直接跳过；改为查合约现价当基准移损（同无档位盈利消息）。
            log.warning("%s 收到 TP%d 通知但目标价清单为空，改用合约现价移损",
                        sym, ev.level)
            await self._handle_profit_move(ev)
            return

        n = len(tp_all)
        # 2026-11-23：ch2 多数信号只有 2 档（tp1/tp2），但频道常喊「第三止盈」。
        # 以前 ev.level>n 直接跳过 → 末档追踪止盈不执行，仓位挂在旧止盈上。
        # 现在按「频道喊到或超过末档 = 末档到达」处理，钳制到 n。
        # 只有档位清单为空才跳过（上面已处理）。
        effective_level = min(ev.level, n)
        if ev.level > n:
            log.info("%s 收到 TP%d 通知，但该仓只有 %d 档，按末档 TP%d 处理",
                     sym, ev.level, n, n)
        level = effective_level

        target = tp_all[level - 1]
        tp3 = tp_all[-1]                      # 末档目标（2 档时是 TP2，3 档时是 TP3）
        direction = info.get("direction", "")
        cur_sl = info.get("sl")
        entry = info.get("entry")
        is_last = level >= n                  # 末档（2档是TP2 / 3档是TP3 / 1档是TP1）
        is_second_last = (n >= 2 and level == n - 1)   # 倒数第二档

        # 回放模拟：旧行为是到末档就直接平仓释放槽位。
        # 新策略要求末档继续持有并追踪止盈，所以默认不再模拟平仓；
        # 只有显式开启 replay_close_on_last 才平（给老的回放统计用）。
        if self.sim_close and is_last and getattr(self, "replay_close_on_last", False):
            try:
                self.ex.dry.remove(sym)
            except Exception:
                pass
            self.ex.pending.remove(sym)
            self.stats["close"] += 1
            log.info("🎯 %s 到达末档 TP%d，按回放配置模拟平仓，释放仓位槽", sym, level)
            return

        # 当前挂着的止盈价（此前可能已被上移过）
        cur_tp = info.get("tp") or tp3
        up = 1.01 if direction != "short" else 0.99      # 止盈往趋势方向移动

        if is_last:
            # 末档：在当前止盈价基础上再上移 1%，继续吃趋势
            new_tp = cur_tp * up
            log.info("%s 到达末档 TP%d，止盈再上移 1%%：%.8g → %.8g（继续持有博趋势）",
                     sym, level, cur_tp, new_tp)
        elif is_second_last:
            # 倒数第二档（TP2）：止盈必须先抬到末档 TP3 上方 1%，
            # 否则价格走到 TP3 时止盈单直接成交平仓，「末档再上移」根本执行不到
            new_tp = tp3 * up
            log.info("%s 到达倒数第二档 TP%d，止盈抬到末档 TP3 上方 1%%：%.8g → %.8g",
                     sym, level, cur_tp, new_tp)
        else:
            new_tp = tp3                        # TP1：止盈保持 TP3

        # ★ tp_all 是频道给的「原始目标价」，只用来算止损，绝不改写。
        # 以前把末档也改成新止盈价，导致下次同档到达时止损用新价算，越抬越高。
        new_tp_all = list(tp_all)

        # 止损移到目标价「外侧」0.5%：空单在上方，多单在下方
        if direction == "short":
            new_sl = target * 1.005
            if cur_sl and new_sl >= cur_sl:
                log.info("%s TP%d 到达，新止损 %.8g 不优于当前 %.8g，保持不动",
                         sym, level, new_sl, cur_sl)
                self.stats["skip"] += 1
                return
        else:
            new_sl = target * 0.995
            if cur_sl and new_sl <= cur_sl:
                log.info("%s TP%d 到达，新止损 %.8g 不优于当前 %.8g，保持不动",
                         sym, level, new_sl, cur_sl)
                self.stats["skip"] += 1
                return

        # 边界校验：止盈价位写错（比如 1-2-3 实际应是 100-200-300）时，
        # 算出的止损会跑到入场价另一侧极远处，挂上去等于没有止损
        if entry and entry > 0:
            bad = (direction == "short" and new_sl < entry * 0.5) or \
                  (direction != "short" and new_sl > entry * 1.5)
            if bad:
                log.warning("%s TP%d 价位异常：目标 %.6g，入场 %.6g，"
                            "算出的止损 %.6g 超出 ±50%% 边界，跳过移动止损",
                            sym, level, target, entry, new_sl)
                self.ex._critical(
                    f"⚠️ {sym} TP{level} 价位异常\n"
                    f"   目标价 {target:.6g}，入场 {entry:.6g}\n"
                    f"   算出的止损 {new_sl:.6g} 超出 ±50%，已跳过\n"
                    f"   当前仍是旧止损 {cur_sl}",
                    key=f"trail_bad_{sym}")
                self.stats["ignore"] += 1
                return

        # 现价预检（2026-11-30 重写）：
        # 旧逻辑只比 new_sl 和 entry，放过了「相对 entry 是盈利侧、但相对现价
        # 会被立即触发」的价位 → 币安 -2021，amend 已撤旧单、新单挂不上、
        # 回滚也失败（回滚价同样在现价错误一侧）→ 3 次重试全败、白烧 34 次权重。
        # 现在直接按「止损单会不会立即触发」判断（workingType=MARK_PRICE）：
        #   多单 SELL 止损：triggerPrice 必须 < 现价，否则立即触发
        #   空单 BUY  止损：triggerPrice 必须 > 现价，否则立即触发
        # 留 0.05% 缓冲，避免卡在边界被拒。命中就跳过移损、保留现有止损，
        # 不撤单、不挂单、不烧权重。dry-run/回放无真实价格，跳过此检查。
        if not self.ex.dry_run:
            try:
                # 2026-12-01：必须用最新 mark 价。3 秒缓存里可能是开仓时
                # 查的旧价，收到 TP 通知时拿它判「会不会立即触发」会误判，
                # 导致 TP1 挂不上、直接退到成本保本。
                try:
                    mark_now = self.ex.c.get_mark_price(sym, force=True)
                except TypeError:   # 兼容没有 force 参数的桩/旧接口
                    mark_now = self.ex.c.get_mark_price(sym)
                buf = 0.0005
                would_trigger = False
                if mark_now > 0:
                    if direction == "short":
                        would_trigger = new_sl <= mark_now * (1 + buf)
                    else:
                        would_trigger = new_sl >= mark_now * (1 - buf)
                if would_trigger:
                    # 2026-11-30 用户要求完整回退链：
                    # TP3挂不上→TP2→TP1→成本；TP2→TP1→成本；TP1→成本。
                    # 逐级检查「会不会立即触发」+「是否优于当前止损」，
                    # 取第一个能挂上的；全不行才真跳过。
                    chain = self._sl_fallback_chain(
                        level, tp_all, entry, direction)
                    picked = None
                    for label, price in chain[1:]:   # chain[0] 就是当前失败的目标价
                        _trig = (price <= mark_now * (1 + buf) if direction == "short"
                                 else price >= mark_now * (1 - buf))
                        _better = (price < cur_sl if direction == "short"
                                   else price > cur_sl) if cur_sl else True
                        if not _trig and _better:
                            picked = (label, price)
                            break
                    if picked:
                        log.warning("%s TP%d 目标止损 %.8g 会被立即触发(-2021)，"
                                    "回退到 %s 止损 %.8g",
                                    sym, level, new_sl, picked[0], picked[1])
                        self.ex._alert(
                            f"🛡️ {sym} TP{level} 价格已回落，目标止损会被立即触发；"
                            f"已回退到 {picked[0]} 止损 {picked[1]:.8g}，"
                            f"宁可少赚不亏。当前止损 {cur_sl}")
                        new_sl = picked[1]
                    else:
                        log.warning("%s TP%d 目标止损 %.8g 会被立即触发(-2021)；"
                                    "回退链 %s 全部不可用，跳过移损，"
                                    "保留当前止损 %.8g",
                                    sym, level, new_sl,
                                    [(l, f"{p:.8g}") for l, p in chain], cur_sl)
                        self.ex._alert(
                            f"⏭️ {sym} TP{level} 移损跳过：价格已回落，"
                            f"目标止损和所有回退档位都会被立即触发（-2021）。"
                            f"当前止损 {cur_sl} 保持不变，仓位仍有保护")
                        self.stats["skip"] += 1
                        return
            except Exception as e:
                # 取现价失败：不阻断移损（否则一次抖动就永久错过），
                # executor 有失败回滚兜底。
                log.warning("%s TP%d 取现价失败（%s），跳过现价预检、继续移损",
                            sym, level, e)

        # 2026-12-11：改成「尝试移损」——旧文案在 amend 【之前】就说
        # 「止损上移到 X」，实际 amend 可能失败（无持仓/缓存滞后），
        # 实盘 TAG 就是看到这条成功日志以为移了，结果保护单被撤。
        # 是否真的成功看后面的邮件【TPN止盈移损】或失败告警。
        log.info("🎯 %s 到达 TP%d(%.8g)，尝试移损到 %.8g，止盈挂 %.8g%s",
                 sym, level, target, new_sl, new_tp,
                 "（末档追踪 +1%）" if is_last else f"（继续博 TP{min(n, 3)}）")
        try:
            r = await asyncio.to_thread(
                self.ex.amend_protection, sym, new_tp, new_sl, new_tp_all, True)
        except Exception as e:
            # 移动止损抛异常也要重试，否则止损永远停在旧位置
            log.exception("%s TP%d 移动止损异常: %s", sym, level, e)
            self.stats["fail"] += 1
            self.buf.restore(sym, new_tp, new_sl, new_tp_all, relaxed=True)
            self.ex._critical(
                f"⚠️ {sym} TP{level} 移动止损异常：{e}\n"
                f"   已放回重试队列，当前止损仍在旧位置",
                key=f"trail_err_{sym}")
            return
        if r.ok:
            self.stats["trail"] += 1
            log.info("✅ %s TP%d 移损成功确认：止损 %.8g，止盈 %.8g（仓位继续）",
                     sym, level, new_sl, new_tp)
        else:
            # 2026-11-30：-2021（立即触发）时按回退链逐级重试：
            # TP3→TP2→TP1→成本，取第一个能挂上的。预检已拦大部分，
            # 但取现价失败/价格瞬间跳动时仍可能走到这里。
            _err = str(getattr(r, "error", "") or "")
            _was_2021 = ("-2021" in _err or "immediately trigger" in _err.lower())
            if _was_2021:
                chain = self._sl_fallback_chain(level, tp_all, entry, direction)
                retried = []
                # 2026-12-08：回退链最多 10 档，每档一次完整 amend=242 权重，
                # 一条 TP_HIT 就能烧 2420 权重、把单个 bot 的 IP 权重打满。
                # 限制为最多 2 次尝试，其余交退避重试队列（30s 后），
                # 保护效果不变（最终仍会挂上回退止损），但权重摊到时间上。
                _chain_budget = 2
                for label, price in chain[1:]:
                    if len(retried) >= _chain_budget:
                        log.warning("%s TP%d 回退链本轮已达预算%d次，"
                                    "剩余档位交退避重试", sym, level, _chain_budget)
                        break
                    _better = (price < cur_sl if direction == "short"
                               else price > cur_sl) if cur_sl else True
                    if not _better:
                        continue
                    retried.append(label)
                    try:
                        r2 = await asyncio.to_thread(
                            self.ex.amend_protection, sym, new_tp, price,
                            new_tp_all, True)
                        if r2.ok:
                            self.stats["trail"] += 1
                            self.ex._alert(
                                f"🛡️ {sym} TP{level} 目标止损被币安拒绝，"
                                f"已回退到 {label} 止损 {price:.8g}（宁可少赚不亏）")
                            return
                        _err = str(getattr(r2, "error", "") or "")
                    except Exception as e2:
                        _err = str(e2)
                if retried:
                    log.warning("%s TP%d 回退链 %s 全部挂单失败（%s）",
                                sym, level, retried, _err)
            self.stats["fail"] += 1
            # 移动止损失败必须重试：否则止损永远停在旧位置，风险敞口一直扩大
            log.warning("%s TP%d 移动止损失败（%s），放入缓存等重试",
                        sym, level, _err)
            # 2026-12-08：回退链预算耗尽时，重试若再从原始 new_sl 开始会
            # 重复走整条链、反复烧权重。改为把最保守的「成本保本价」放进
            # 重试队列（一定能挂上），下一次退避到期后一次成功，不再循环。
            _retry_sl = new_sl
            if _was_2021:   # 只有 -2021（立即触发）才退到保本价重试
                try:
                    _last_chain = self._sl_fallback_chain(
                        level, tp_all, entry, direction)
                    if _last_chain:
                        _retry_sl = _last_chain[-1][1]
                        log.info("%s TP%d 回退预算耗尽，下次改用最保守止损 "
                                 "%.8g（避免重试再烧整条链）",
                                 sym, level, _retry_sl)
                except Exception:
                    pass
            self.buf.restore(sym, new_tp, _retry_sl, new_tp_all, relaxed=True)

    async def _handle_profit_move(self, ev: sp.ParsedEvent):
        # 2026-12-03：旧盈利移损消息同理，断线补发时现仓可能已换。
        _ma = getattr(self.cfg, "max_signal_age_sec", 0) or 0
        if _ma > 0 and self._msg_age is not None and self._msg_age > _ma:
            log.warning("跳过 %s 盈利移损：已发出 %.0f 秒（上限 %d 秒），旧信号不追",
                        ev.symbol or "-", self._msg_age, _ma)
            self.stats["ignore"] += 1
            return
        """带币种 + 盈利语境但没写 TP 档位/价位 → 查合约现价移损。

        用户 2026-12-02 规则：做多止损挂现价【下方】按 profit_trail_min_pct 档位（线上 1.5%）；
        做空挂现价【上方】同档位。止盈保持原样不动。
        传出价位后由 amend_protection 处理（它内部有 -2021 及撤单/挂单兜底）。
        """
        sym = ev.symbol
        info = self.ex.pending.get(sym) if sym else None
        if not info:
            log.info("盈利移损 %s：无持仓记录，跳过", sym or "-")
            self.stats["skip"] += 1
            return
        # 2026-12-03：放宽到 provisional（兜底保护）仓——RIVER 那种「频道喊到
        # TP1 但真实 TPSL 从没挂上」的仓就停在这里，必须能按现价移损锁利。
        _st = info.get("status", "provisional")
        if _st not in ("protected", "provisional"):
            log.info("盈利移损 %s：状态 %s 不支持，跳过", sym or "-", _st)
            self.stats["skip"] += 1
            return
        direction = (info.get("direction") or "").lower()
        if direction not in ("long", "short"):
            log.warning("盈利移损 %s：方向未知(%s)，跳过", sym, direction)
            self.stats["skip"] += 1
            return
        # 兜底仓没有 sl/tp 字段，用 provisional_* 作为当前保护价
        cur_sl = (info.get("sl") or info.get("provisional_sl") or 0.0)
        cur_tp = (info.get("tp") or info.get("provisional_tp"))
        tp_all = info.get("tp_all") or []
        try:
            try:
                px = self.ex.c.get_mark_price(sym, force=True)
            except TypeError:
                px = self.ex.c.get_mark_price(sym)
        except Exception as e:
            log.warning("盈利移损 %s：查现价失败(%s)，跳过", sym, e)
            self.ex._alert(f"⚠️ {sym} 盈利移损查现价失败，本次未移动止损：{e}")
            self.stats["skip"] += 1
            return
        if not px or px <= 0:
            log.warning("盈利移损 %s：现价无效(%s)，跳过", sym, px)
            self.stats["skip"] += 1
            return
        # 2026-12-14：来自「接近TPn / 即将到TPn」的移损（还没真到目标），
        # 只在【盈利侧】才收紧。用户口径是「至少不会亏」：
        #   · 价格已过入场价 → 按配置档位锁利，稳赚不赔
        #   · 价格还在入场价另一侧 → 说明只是「接近」，硬收紧会把一次
        #     正常回调扫出局，保留原止损更合理
        if getattr(ev, "note", "") == "near_tp":
            _entry = float(info.get("entry") or 0)
            if _entry > 0:
                _in_profit = (px > _entry) if direction == "long" else (px < _entry)
                if not _in_profit:
                    log.info("盈利移损 %s：现价 %.8g 仍在入场 %.8g 的亏损侧"
                             "（只是接近 TP，还没到），保留原止损不动",
                             sym, px, _entry)
                    self.stats["skip"] += 1
                    return
        # 2026-12-03：用户明确规则「0.3% 挂不上就 1%，再 1.5%」——
        # 必须【当场逐档重试】，不是只挑第一档失败后等下轮（下轮还是同一价）。
        # 2026-12-21（用户口径）：给盈利侧呼吸空间——最小 1.5%，不再 0.3% 洗仓。
        # 浮盈早期贴现价太近会把正常回调当成止损，STRK 就是这样丢掉 TP2/TP3 大行情。
        # 2026-12-31：档位必须是【绝对档位】。旧版 (min, 2min, 3min) 在 12-28
        # 把 profit_trail_min_pct 由 0.3 调到 1.5 后被放大成 1.5/3/4.5%，
        # -2021 逐档退让会把止损推到现价外 4.5%，锁利大幅缩水甚至落到亏损侧。
        # 现在：第一档不低于 min，后续是固定绝对档位（最远 1.5%），去重。
        _min_trail = float(getattr(self.cfg, "profit_trail_min_pct", 0.3) or 0.3) / 100
        _steps = []
        for pct in (0.003, 0.01, 0.015):
            p = max(pct, _min_trail)
            if not _steps or abs(p - _steps[-1]) > 1e-12:
                _steps.append(p)
        cands = []
        for pct in _steps:
            price = px * (1 + pct) if direction == "short" else px * (1 - pct)
            label = f"现价{'上' if direction == 'short' else '下'}{int(pct*1000)/10:g}%"
            better = (price < cur_sl) if direction == "short" else (price > cur_sl)
            if cur_sl and not better:
                continue
            cands.append((label, price))
        if not cands:
            log.info("盈利移损 %s：现价档位均不优于当前止损 %.8g，保持不动",
                     sym, cur_sl)
            self.stats["skip"] += 1
            return
        _last_err = ""
        for _i, (label, new_sl) in enumerate(cands):
            log.info("💰 %s 盈利移损（现价 %.8g）→ %s 止损 %.8g%s，止盈保持 %s",
                     sym, px, label, new_sl,
                     f"（第{_i+1}档，共{len(cands)}档）" if len(cands) > 1 else "",
                     cur_tp)
            try:
                r = await asyncio.to_thread(
                    self.ex.amend_protection, sym, cur_tp, new_sl, tp_all, True)
            except Exception as e:
                _last_err = str(e)
                log.warning("%s 盈利移损 %s 改单异常: %s", sym, label, e)
                continue
            if r.ok:
                self.stats["trail"] += 1
                getattr(self, "_be_retry", {}).pop(sym, None)
                self.ex._alert(
                    f"💰 {sym} 盈利移损成功：{label} 止损 {new_sl:.8g}"
                    f"（现价 {px:.8g}），止盈不变")
                return
            _last_err = str(getattr(r, "error", "") or "")
            _immediate = ("-2021" in _last_err
                          or "immediately trigger" in _last_err.lower())
            log.warning("%s 盈利移损 %s 失败（%s）%s", sym, label, _last_err,
                        "，退下一档" if _immediate and _i < len(cands) - 1 else "")
            if not _immediate:
                break        # 非「立即触发」的错误不是价位问题，退档无意义
        # 所有档位都失败：入重试队列（用最保守的第 1 档，末档太危险）
        self.stats["fail"] += 1
        log.warning("%s 盈利移损所有档位失败（%s），止损保持 %.8g",
                    sym, _last_err, cur_sl)
        self.ex._critical(
            f"⚠️ {sym} 盈利移损失败（"
            + "/".join(f"{p*100:g}" for p in _steps) + "% 都挂不上）：" + _last_err + chr(10)
            + f"   已放入重试队列，当前止损仍在 {cur_sl:.8g}", key=f"pm_fail_{sym}")
        _pmr = getattr(self, "_be_retry", {})
        _pmr[sym] = {"sl": cands[0][1], "retry": 0}
        self._be_retry = _pmr

    async def _probe_auto_breakeven(self):
        """2026-12-18：K线主动保本——不依赖频道喊话。

        有 protected / provisional 仓时查现价，浮盈 >= auto_be_pct% 就把止损移到
        成本+0.5%（复用 _handle_breakeven，保留其「不优于当前止损就跳过」的
        幂等保护）。2026-12-31 放宽到兜底仓：_handle_profit_move / _be_retry 在
        12-03 已放宽，这里漏了，导致只有 7%/5% 兜底保护的仓浮盈到 1.5% 仍不上保本。
        只做【收紧保护】，不会平仓；止损仍挂交易所 algo 单。
        返回本轮发出的币安请求次数（premiumIndex 权重 1）。
        """
        pct = float(getattr(self.cfg, "auto_be_pct", 1.5) or 0)
        if pct <= 0:
            return 0
        pending = self.ex.pending.all()
        if not pending:
            return 0
        calls = 0
        for sym, info in pending.items():
            # 2026-12-31：与 _handle_profit_move / _be_retry 口径一致，兜底仓也保本。
            if info.get("status", "provisional") not in ("protected", "provisional"):
                continue
            entry = float(info.get("entry") or 0)
            if entry <= 0:
                continue
            direction = (info.get("direction") or "").lower()
            if direction not in ("long", "short"):
                continue
            try:
                try:
                    px = self.ex.c.get_mark_price(sym, force=True)
                except TypeError:
                    px = self.ex.c.get_mark_price(sym)
            except Exception as e:
                log.debug("主动保本 %s 查现价失败: %s", sym, e)
                continue
            calls += 1
            if not px or px <= 0:
                continue
            # 浮盈百分比：多单涨、空单跌
            float_pct = ((px - entry) / entry * 100 if direction == "long"
                         else (entry - px) / entry * 100)
            if float_pct < pct:
                continue
            # 目标保本价 = 成本+0.5%（多）/ 成本-0.5%（空），与频道保本口径一致
            target = entry * 1.005 if direction == "long" else entry * 0.995
            # 兜底仓的止损在 provisional_sl（没有 sl 字段），不读会当成 0，
            # 每轮都重复触发改单烧权重。
            cur_sl = float(info.get("sl") or info.get("provisional_sl") or 0)
            # 幂等：目标没有优于当前止损就跳过（防止每轮重复改单烧权重）
            if direction == "long" and target <= cur_sl:
                continue
            if direction == "short" and cur_sl > 0 and target >= cur_sl:
                continue
            # 目标已在现价错误一侧（会立即触发）→ 交给 _handle_breakeven 的现价校验
            log.info("🔒 %s K线主动保本：浮盈 %.2f%% ≥ %.2f%%，目标止损 %.8g（当前 %.8g）",
                     sym, float_pct, pct, target, cur_sl)
            _ev = sp.ParsedEvent(sp.BREAKEVEN, symbol=sym, raw="auto_breakeven")
            # 主动保本不是频道消息，不受 max_signal_age 限制。
            # 临时清空 _msg_age，避免残留旧消息时间让保本被误判"过期"跳过。
            _saved_age = self._msg_age
            self._msg_age = None
            try:
                await self._handle_breakeven(_ev)
            except Exception as e:
                log.warning("%s K线主动保本改单异常: %s", sym, e)
            finally:
                self._msg_age = _saved_age
        return calls

    async def _handle_breakeven(self, ev: sp.ParsedEvent):
        # 2026-12-03：旧保本指令同理，断线补发时现仓可能已换。
        _ma = getattr(self.cfg, "max_signal_age_sec", 0) or 0
        if _ma > 0 and self._msg_age is not None and self._msg_age > _ma:
            log.warning("跳过 %s 保本损：已发出 %.0f 秒（上限 %d 秒），旧价位不追",
                        ev.symbol or "-", self._msg_age, _ma)
            self.stats["ignore"] += 1
            return
        """成本损/保本损 + 浮盈类：把止损移到成本上方 0.5%，止盈不变。

        2026-12-17 用户口径：保本类（带保本/成本损）与浮盈类（进场浮盈中/
        翻倍獲利/接近TP/差一点TP）统一走这里 → 止损挂「成本+0.5%」；
        TP 到达仍由 _handle_tp_hit 走原阶梯移损（移到对应位置下方）。
        频道写法如「#INX 獲利中 穩健帶成本損」「浮盈过半，减仓带上保本再去格局」。
        无币种时：仅当账户只有 1 个仓位时才归属；若消息还带了价位，
        需与该仓成本/现价接近（±20%）才执行，避免把战绩数字误当价位。
        只在该币有 pending、且是 protected 时动手；无仓/兜底仓不动，
        否则可能把兜底保护改成一个没有真实止盈配合的价位。
        """
        sym = ev.symbol
        if not sym:
            pending = self.ex.pending.all()
            # 2026-11-29：必须和「实际持仓」交叉核对。pending 可能有崩溃遗留的
            # 残留项（实际已平），只凭 pending 唯一就归属会改错仓 → 用保本
            # 名义把一个已平的仓改了止损，甚至把止损挂到别的在持仓上。
            live_syms = {str(p.get("symbol") or "").upper()
                         for p in self._actual_positions()}
            candidates = {s: v for s, v in pending.items()
                          if s.upper() in live_syms} if live_syms else pending
            if len(candidates) == 1:
                only_sym, only_info = next(iter(candidates.items()))
                be_price = getattr(ev, "be_price", None)
                if be_price is not None:
                    # 消息价位须与唯一持仓的成本或现价接近（±20%）
                    entry = only_info.get("entry") or 0.0
                    mark = 0.0
                    try:
                        mark = float(self.ex.c.get_mark_price(only_sym) or 0.0)
                    except Exception:
                        pass
                    refs = [p for p in (entry, mark) if p > 0]
                    if refs and not any(abs(be_price - r) / r <= 0.20 for r in refs):
                        log.warning("无币种成本损价位 %.6g 与唯一持仓 %s "
                                    "成本/现价 %s 都不接近，跳过不猜",
                                    be_price, only_sym, refs)
                        self.stats["skip"] += 1
                        return
                sym = only_sym
                log.info("无币种成本损，归属唯一持仓 %s（消息价位 %s）",
                         sym, getattr(ev, "be_price", None))
            else:
                log.info("无币种成本损：候选仓位 %d 个（%s），无法确定归属，跳过",
                         len(candidates), list(candidates)[:5])
                self.stats["skip"] += 1
                return
        info = self.ex.pending.get(sym) or {}
        if not info:
            log.info("成本损 %s：本地无该仓 pending，忽略", sym)
            self.stats["ignore"] += 1
            return
        entry = info.get("entry") or 0.0
        if entry <= 0:
            log.warning("成本损 %s：无入场价，无法算成本位，忽略", sym)
            self.stats["skip"] += 1
            return
        direction = (info.get("direction") or "").lower()
        # 成本上方 0.5%：多单在成本之上，空单在成本之下（2026-12-17 用户口径 0.5%）
        new_sl = entry * 1.005 if direction == "long" else entry * 0.995
        # 2026-12-07：必须校验新止损是否已经在现价的「错误一侧」。
        # 多单成本损价在成本上方，若当前只涨了 0.2%（mark < entry*1.005），
        # 新止损高于现价 → 挂出即触发（-2021），回滚后 _be_retry 再失败 3 次，
        # 白烧权重且保本永远不生效。现价还没到成本损位就跳过，等涨到再挂。
        try:
            _mk = await asyncio.to_thread(self.ex.c.get_mark_price, sym)
        except Exception:
            _mk = 0.0
        if _mk > 0:
            if direction == "long" and new_sl >= _mk * 0.9995:
                log.info("成本损 %s：新止损 %.8g 已接近/高于现价 %.8g，"
                         "价格还没走够，跳过（等更高再挂）", sym, new_sl, _mk)
                self.stats["skip"] += 1
                return
            if direction == "short" and new_sl <= _mk * 1.0005:
                log.info("成本损 %s：新止损 %.8g 已接近/低于现价 %.8g，"
                         "价格还没走够，跳过（等更低再挂）", sym, new_sl, _mk)
                self.stats["skip"] += 1
                return
        cur_sl = info.get("sl") or 0.0
        # 只在能改善保护时移：新止损必须比现止损更靠近成本/更优
        if direction == "long" and new_sl <= cur_sl:
            log.info("成本损 %s：新止损 %.8g 不优于当前 %.8g，跳过",
                     sym, new_sl, cur_sl)
            self.stats["skip"] += 1
            return
        if direction == "short" and new_sl >= cur_sl > 0:
            log.info("成本损 %s：新止损 %.8g 不优于当前 %.8g，跳过",
                     sym, new_sl, cur_sl)
            self.stats["skip"] += 1
            return
        # 止盈不变：完全保留现有 tp / tp_all；relaxed=True 允许止损进盈利区
        cur_tp = info.get("tp")
        tp_all = list(info.get("tp_all") or [])
        log.info("🔒 %s 成本损：止损 %.8g → %.8g（成本 %.8g 上方0.5%%），止盈保持 %s",
                 sym, cur_sl, new_sl, entry, cur_tp)
        try:
            r = await asyncio.to_thread(
                self.ex.amend_protection, sym, cur_tp, new_sl, tp_all, True)
        except Exception as e:
            log.exception("%s 成本损改单异常: %s", sym, e)
            self.ex._critical(f"⚠️ {sym} 成本损改单异常：{e}", key=f"be_err_{sym}")
            self.stats["fail"] += 1
            return
        if r.ok:
            self.stats["trail"] += 1
            self._mark_cost_exit(sym)
            self.ex._alert(f"🔒 {sym} 已上成本损：止损 {new_sl:.8g}，止盈不变")
        else:
            # 2026-11-29：不能用 TPSLBuffer.restore —— 它要求 tp+sl 都有才 ready，
            # 保本移损 tp=None 时放进去永远不会被重试（静默丢失）。
            # 改用独立的保本重试集合，由 housekeeping 每轮重试（最多3次）。
            log.warning("%s 成本损改单失败（%s），放入保本重试队列", sym, r.error)
            if not hasattr(self, "_be_retry"):
                self._be_retry = {}
            self._be_retry[sym] = {"sl": new_sl, "retry": 0}
            self.stats["fail"] += 1

    def _mark_cost_exit(self, sym: str):
        """2026-12-11：标记该仓「已上成本损」，平仓时不计入连亏。

        pending.add 会在 amend 时覆盖 info，标记靠 add 内的保留逻辑存活；
        这里在 amend 成功后写一次，确保重试成功路径也能打上。
        2026-12-14：必须走 pending.mark_cost_exit()（落盘）。旧版只改内存
        引用，进程重启后标记丢失 → 保本平仓被计入连亏 → 熔断误触发。
        """
        try:
            self.ex.pending.mark_cost_exit(sym)
        except Exception as e:
            log.debug("标记成本损 %s 失败: %s", sym, e)

    def _actual_positions(self):
        """账户当前所有实际持仓（用于无币种离场归属）"""
        try:
            if getattr(self.ex, "dry_run", False):
                return list(self.ex.dry.all())
            return list(self.ex.c.get_positions())
        except Exception as e:
            log.warning("查询实际持仓失败: %s", e)
            return []

    async def _handle_close(self, ev: sp.ParsedEvent):
        # 2026-12-03：旧离场信号必须拦。断线重连时 TG 会补发停机期间的
        # 「X 出局」；若这期间我们已按新信号开了仓，拿旧离场去平就是误平好仓。
        # OPEN/TP_HIT 早有时效检查，CLOSE 漏了——这里补上。
        max_age = getattr(self.cfg, "max_signal_age_sec", 0) or 0
        if max_age > 0 and self._msg_age is not None and self._msg_age > max_age:
            log.warning("跳过 %s 离场信号：已发出 %.0f 秒（上限 %d 秒），"
                        "可能是断线补发的旧信号，不平仓",
                        ev.symbol or "-", self._msg_age, max_age)
            self.stats["ignore"] += 1
            return
        sym = ev.symbol
        # 2026-11-23：频道喊「出局/跑了/成本出了」常不带 #币种。
        # 用户设了 skip_new_if_position_open（一次一仓），归属唯一持仓是安全的；
        # 多仓时不猜，告警让手动平 —— 猜错会平掉好仓。
        if not sym:
            poss = self._actual_positions()
            if len(poss) == 1:
                sym = (poss[0].get("symbol") or "").upper()
                log.info("离场信号无币种，归属唯一实际持仓 %s", sym)
            elif len(poss) > 1:
                detail = "、".join(str(p.get("symbol")) for p in poss[:5])
                log.warning("离场信号无币种，但账户有 %d 个持仓（%s），无法确定平哪个，跳过",
                            len(poss), detail)
                self.ex._critical(
                    f"⚠️ 收到离场信号但没带币种，账户有 {len(poss)} 个持仓（{detail}），"
                    f"已跳过不猜。请手动执行：python main.py close --symbol <币种>",
                    key="close_nosym_ambiguous")
                self.stats["skip"] += 1
                return
            else:
                log.info("离场信号无币种，但账户当前无持仓，跳过")
                self.stats["skip"] += 1
                return
        # 方向对不上就不平：频道的旧仓离场通知会滞后发出，
        # 若这期间我们已按新信号反手开了仓，平掉的就是好仓（误平仓）
        if ev.direction:
            cur = self._current_side(sym)
            if cur and cur != ev.direction:
                log.info("%s 离场信号方向 %s 与当前持仓 %s 不符，跳过（防误平新仓）",
                         sym, ev.direction.upper(), cur.upper())
                self.stats["skip"] += 1
                return
        # 2027-01-01：该币有限价挂单 → 平仓信号先撤挂单。
        # 频道喊出局说明挂单计划作废；不撤的话几小时后成交就是逆频道操作
        _wk = self.ex.pending.working()
        if sym in _wk:
            await asyncio.to_thread(self.ex.cancel_working,
                                    sym, "频道平仓信号，挂单计划作废")
        log.info("📤 离场信号 %s%s", sym,
                 f"（{ev.direction.upper()}）" if ev.direction else "")
        r = await asyncio.to_thread(self.ex.close, sym, "tg-signal")
        if r.ok:
            self.stats["close"] += 1
        elif r.error and "无持仓" in r.error:
            # 仓位可能已被交易所条件单平掉，属正常情况
            log.info("%s 离场信号但无持仓（可能已被止盈止损单平掉）", ev.symbol)
            self.stats["skip"] += 1
        else:
            self.stats["fail"] += 1
            # 2026-12-02：executor.close 的所有失败路径都已 _critical
            # （close_exc_/close_left_/close_verify_/no_fill），这里再发一封
            # 「离场失败」是重复告警——用户同一事件收到两封邮件。只记日志。
            log.error("离场失败 %s: %s（executor 已发告警邮件）", ev.symbol, r.error)

    # ---------------- 挂单（限价）跟单 ----------------
    async def _place_limit_signal(self, ev: sp.ParsedEvent, is_light: bool):
        """挂单计划 → 挂 LIMIT 单等成交（2027-01-01 用户确认）。

        仓位口径：挂单计划一律按轻仓 10% 保证金跟（频道挂单文案固定
        「注意小倉帶好止損」，定位就是小仓埋伏；成交后是 light 仓，
        不占 max_open_positions 的常规槽位，与市价常规仓正交）。
        挂单本身最多同时 2 个（复用 max_open_positions 值），满仓时
        也能挂——挂单等的是回调，不与市价仓抢槽位。
        RSI/资金费率过滤不适用于挂单——成交发生在未来，当下查的是
        过时状态。
        """
        sym = ev.symbol
        if getattr(self.cfg, "skip_new_if_position_open", False):
            poss = self._open_positions()
            if poss:
                log.info("跳过 %s 挂单：账户仍有 %d 个未平仓位（不平不开新仓）",
                         sym, len(poss))
                self.stats["ignore"] += 1
                return
        working = self.ex.pending.working()
        if sym in working:
            await asyncio.to_thread(self.ex.cancel_working,
                                    sym, "频道更新挂单计划，撤旧挂新")
            working = self.ex.pending.working()
        max_pos = int(getattr(self.cfg, "max_open_positions", 2) or 2)
        if len(working) >= max_pos:
            log.info("跳过 %s 挂单：已有 %d 个挂单在等成交（上限 %d）",
                     sym, len(working), max_pos)
            self.stats["ignore"] += 1
            return
        try:
            bal = await asyncio.to_thread(self.ex.c.get_balance)
            equity = float(bal.get("total") or 0)
        except Exception as e:
            log.warning("%s 挂单前查权益失败: %s，保守放弃", sym, e)
            self.stats["fail"] += 1
            return
        if equity <= 0:
            log.warning("%s 挂单前查权益为 0，保守放弃", sym)
            self.stats["fail"] += 1
            return
        # 挂单计划一律按轻仓跟（见 docstring）：light 仓不占常规槽位，
        # 挂单成交不会挤掉市价常规仓，也不受「已满仓」拦截影响
        use_lev = self.cfg.light_leverage
        use_margin = self.cfg.light_margin_pct
        sig = Signal(
            symbol=sym,
            direction=ev.direction,
            entry=ev.entry,
            tp1=ev.tp,
            sl=ev.sl,
            tp_all=list(ev.tp_all or []),
            leverage=use_lev,
            margin_pct=use_margin,
            light=True,
            entry_low=ev.entry_low,
            entry_high=ev.entry_high,
            signal_id=f"tg-{int(time.time() * 1000)}-{os.urandom(2).hex()}",
            provisional_sl_pct=self.cfg.provisional_sl_pct,
            provisional_tp_pct=self.cfg.provisional_tp_pct,
        )
        r = await asyncio.to_thread(self.ex.place_limit, sig, equity)
        if r.ok:
            self.stats["limit_open"] = self.stats.get("limit_open", 0) + 1
        else:
            log.warning("%s 限价挂单失败: %s", sym, r.error)
            self.stats["fail"] += 1

    async def _check_working_orders(self, working: dict):
        """挂单巡检：成交检测（dry-run 按标记价 / live 查持仓）、超时撤单。

        有 working 挂单时每 15 秒跑一次（成交后要尽快挂保护）；
        无挂单时零请求。
        """
        ttl = int(getattr(self.cfg, "limit_order_ttl_sec", 14400) or 14400)
        now = time.time()
        for sym, info in list(working.items()):
            try:
                created = info.get("created_at")
                if created:
                    age = now - datetime.fromisoformat(created).timestamp()
                    if age > ttl:
                        if await asyncio.to_thread(
                                self.ex.cancel_working, sym,
                                f"超时 {ttl // 3600} 小时未成交"):
                            self.stats["limit_timeout"] = \
                                self.stats.get("limit_timeout", 0) + 1
                        continue
                state = await asyncio.to_thread(
                    self.ex.check_fill, sym, info)
                if state == "filled":
                    ok = await asyncio.to_thread(
                        self.ex.activate_working, sym)
                    if ok:
                        self.stats["limit_filled"] = \
                            self.stats.get("limit_filled", 0) + 1
                elif state == "gone":
                    # 订单消失且无持仓：被手动撤/交易所拒，清记录并告警
                    self.ex.pending.remove(sym)
                    self.ex._alert(
                        f"⚠️ {sym} 限价挂单在交易所已不存在（被手动撤销？），"
                        f"已清掉本地挂单记录")
            except Exception as e:
                log.warning("挂单巡检 %s 异常: %s", sym, e)

    # ---------------- 定时巡检 ----------------
    async def housekeeping(self):
        # 空闲时（没有待管理仓位、没有待重试改单）一个币安请求都不发。
        # 本地的超时检查、告警去重都不需要网络
        last_pos_check = 0.0
        last_auto_be = 0.0
        idle_logged = False
        pos_check_warned = False
        # 2026-12-07：启动后【首次】必须查一次持仓，哪怕 active 为空——
        # 崩溃重启后交易所可能还有仓、pending 却空（裸仓）。.7 版删掉空闲
        # 查询后这个能力一并丢失，裸仓永远不会被发现。只查这一次，查完
        # 恢复零请求，兼顾发现裸仓与省权重。
        _startup_reconcile = True
        while True:
            await asyncio.sleep(15)
            # 整个循环体包在 try 里：一次异常不能把巡检任务搞死
            try:
                now = time.time()
                api_calls = 0
                # 2026-12-14：把 no_signal_alert_min 真正实现掉。
                # 这个配置项以前只在空闲日志里被打印，从来没有任何代码读它
                # 去发提醒（注释写的「见下方 _no_signal 块」并不存在）——
                # 用户设了 180 以为会有兜底，实际 TG 被踢了也毫无感知。
                # 主网无人值守时这是最后一道「bot 还活着吗」的保险。
                _ns_min = getattr(self.cfg, "no_signal_alert_min", 0) or 0
                if _ns_min > 0 and not self._no_signal_alerted:
                    _last_seen = (self._last_any_signal_ts
                                  or getattr(self, "_start_ts", now))
                    if now - _last_seen >= _ns_min * 60:
                        self._no_signal_alerted = True
                        self.ex._critical(
                            f"⏰ 已经 {int((now - _last_seen) // 60)} 分钟没收到"
                            f"任何频道消息（阈值 {_ns_min} 分钟）\n"
                            f"   可能原因：TG session 被踢 / 账号被移出频道 /"
                            f"频道真的安静\n"
                            f"   排查：cd <bot目录> && ./venv/bin/python "
                            f"main.py check\n"
                            f"   收到任意一条消息后本提醒自动恢复",
                            key="no_signal")
                # 缓存超时的止盈止损
                # 2026-11-25：两类告警以前共用 self._warned → 交叉污染。
                # 一个币先触发「半条TPSL」进集合后，即使更危险的「10分钟只有兜底」
                # 也因 sym in _warned 被静默跳过。改用独立集合，各告警各去各的重。
                for sym, part in self.buf.flush_expired(now):
                    if sym not in self._warned_half:
                        self._warned_half.add(sym)
                        self.ex._critical(
                            f"⚠️ {sym} 止盈止损只收到一半（tp={part['tp']} sl={part['sl']}），"
                            f"超过 {self.cfg.tpsl_ttl_sec} 秒未补齐，请手动检查",
                            key=f"tpsl_half_{sym}")
                # 长时间未更新的仓位（每个 symbol 只告警一次，避免每 15 秒刷屏）
                for sym in self.ex.pending.stale(10):
                    if sym not in self._warned_stale:
                        self._warned_stale.add(sym)
                        self.ex._critical(
                            f"⚠️ {sym} 开仓后超过 10 分钟仍未收到真实止盈止损，"
                            f"当前只有兜底保护，请检查频道消息",
                            key=f"tpsl_stale_{sym}")
                # 限价挂单巡检（2027-01-01）：有 working 挂单时每 15 秒检查
                # 一次成交/超时；无挂单时零请求。成交后必须尽快挂保护，
                # 所以不按 pos_check_interval 的 10 分钟节奏。
                _working = self.ex.pending.working()
                if _working:
                    await self._check_working_orders(_working)
                    api_calls += 1
                # 重试之前失败的 amend（最多 3 次，超过就告警放弃）
                # 每轮最多处理 3 个符号：amend 一次 ≈ 14 权重，
                # 几十个符号同时重试会把 2400/分钟 打爆（418 的来源）
                # 2026-12-09：快照必须在【锁内】取。旧版在锁外取 _ready，
                # 若 on_message 持锁期间收到新 TPSL 调用 buf.drop(sym)+feed
                # 新价位，巡检拿着锁外旧快照仍会用旧价位 amend →
                # 新 TPSL 被旧价覆盖（用户改价失效）。
                # 必须持锁：amend 是「撤旧保护单→挂新保护单」的非原子操作。
                # 以前巡检不持锁，与 on_message 的 TPSL 改单/TP移损在线程池并发，
                # 两个 cancel_all→挂单 交错会互相撤掉对方的止损 → 裸仓。
                async with self._lock:
                    _ready = list(self.buf.ready().items())
                    if len(_ready) > 3:
                        log.warning("待重试改单 %d 个，本轮只处理 3 个（控制 API 权重）",
                                    len(_ready))
                    for sym, data in _ready[:3]:
                        if sym not in self.ex.pending.all():
                            self.buf.drop(sym)
                            continue
                        if data.get("retry", 0) > 3:
                            self.buf.drop(sym)
                            self.ex._critical(
                                f"❌ {sym} 止盈止损改单连续失败 3 次，"
                                f"当前仍是兜底保护，请手动执行 amend",
                                key=f"amend_retry_{sym}")
                            continue
                        log.info("重试 amend %s (第 %d 次)", sym, data.get("retry", 0))
                        # 必须带 tp_all 和 relaxed：
                        #  - 不带 tp_all 会丢掉 TP1/TP2 目标价，后续无法移动止损
                        #  - 不带 relaxed 时「移动止损」会被严格价位校验拒掉
                        relaxed = bool(data.get("relaxed"))
                        r = await asyncio.to_thread(
                            self.ex.amend_protection, sym, data["tp"], data["sl"],
                            data.get("tp_all") or [], relaxed)
                        api_calls += 1
                        if r.ok:
                            self.buf.drop(sym)
                            self.stats["amend"] += 1
                        elif self._permanent_amend_err(r.error):
                            # 2026-12-08：业务性错误（-4509 TIF不支持等）
                            # 重试必然失败，直接放弃，省下每轮 242 权重。
                            self.buf.drop(sym)
                            self.ex._critical(
                                f"⚠️ {sym} 改单遇业务性错误，重试无意义已放弃\n"
                                f"   {r.error}\n"
                                f"   仓位仍有止损保护，请手动 amend",
                                key=f"amend_perm_{sym}")
                        else:
                            self.buf.restore(sym, data["tp"], data["sl"],
                                             data.get("tp_all"), relaxed)

                # 2026-11-29：保本移损专用重试队列（tp=None 时 TPSLBuffer 不认，
                # 必须单独处理，否则改单失败后永远不重试）。
                # 2026-12-01：必须和 TPSL 重试共用同一把锁！amend 是
                # 「撤旧保护→挂新保护」非原子操作，两个循环并发改同一个仓
                # 会互相撤掉对方的止损 → 裸仓。
                async with self._lock:
                  _be_retry = getattr(self, "_be_retry", {})
                  for sym in list(_be_retry)[:3]:
                    item = _be_retry[sym]
                    # 2026-12-08：指数退避，避免每 15 秒重试一次把权重打满
                    if time.time() < item.get("next_try_at", 0):
                        continue
                    info = self.ex.pending.get(sym) or {}
                    # 2026-12-06：放宽到 provisional —— profit_move 已支持
                    # 兜底仓（用 prov_sl/prov_tp），它失败入队后若这里仍只认
                    # protected，重试项会被立刻 pop，重试永远不执行。
                    if (not info or info.get("status", "provisional") not in ("protected", "provisional")
                            or item.get("retry", 0) > 3):
                        _be_retry.pop(sym, None)
                        continue
                    cur_tp = info.get("tp")
                    tp_all = list(info.get("tp_all") or [])
                    try:
                        r = await asyncio.to_thread(
                            self.ex.amend_protection, sym, cur_tp, item["sl"],
                            tp_all, True)
                        api_calls += 1
                    except Exception as e:
                        log.warning("保本重试 %s 异常: %s", sym, e)
                        item["retry"] = item.get("retry", 0) + 1
                        item["next_try_at"] = time.time() + min(
                            30 * (2 ** max(0, item["retry"] - 1)), 300)
                        continue
                    if r.ok:
                        _be_retry.pop(sym, None)
                        self.stats["trail"] += 1
                        self._mark_cost_exit(sym)   # 成本损不计连亏
                        self.ex._alert(f"🔒 {sym} 保本移损重试成功")
                    elif self._permanent_amend_err(r.error):
                        _be_retry.pop(sym, None)
                        self.ex._critical(
                            f"⚠️ {sym} 保本移损遇业务性错误，已放弃重试\n"
                            f"   {r.error}", key=f"be_perm_{sym}")
                    else:
                        item["retry"] = item.get("retry", 0) + 1
                        # 2026-12-08：指数退避 30/60/120 秒，防重试风暴
                        item["next_try_at"] = time.time() + min(
                            30 * (2 ** max(0, item["retry"] - 1)), 300)
                        if item["retry"] > 3:
                            _be_retry.pop(sym, None)
                            self.ex._critical(
                                f"⚠️ {sym} 保本移损连续失败3次，请手动执行 amend",
                                key=f"be_retry_{sym}")

                # 已解决的移出告警集合
                active = set(self.ex.pending.all())

                # 2026-12-18：K线主动保本（每 N 秒一次，有仓才查现价）。
                # 与频道喊话无关——频道不喊保本时也能锁住浮盈，避免反转被扫止损。
                _be_sec = int(getattr(self.cfg, "auto_be_check_sec", 60) or 0)
                if (_be_sec > 0 and active
                        and now - last_auto_be >= _be_sec):
                    last_auto_be = now
                    _be_calls = await self._probe_auto_breakeven()
                    api_calls += _be_calls
                self._warned &= active
                self._warned_half &= active
                self._warned_stale &= active

                # 仓位已经被止损/止盈单平掉的，pending 记录要清掉，
                # 否则会一直误报「超过 10 分钟未更新」。
                # 关键：只在「有待管理仓位」且距上次检查够久时才连币安，
                # 空闲时（active 为空）完全不发请求 —— 以前这里每 15 秒
                # 无条件查一次持仓，是「没信号也一直连币安」的根源
                # 2026-12-04：删掉「空闲时也每5分钟查一次裸仓」——
                # 用户一个bot一个账户、没信号就是没持仓，主动查币安纯属浪费
                # 权重（positionRisk×5，两bot一天2880权重），还是418元凶。
                # 改为：active 空时【零请求】，只用本地计时做「长时间无信号」
                # 提醒（见下方 _no_signal 块），完全不碰 API。
                # 真正需要查持仓的是有 active 仓时的对账，保留。
                _idle_check = False
                _force_rc = getattr(self, "_force_reconcile", 0)
                if (not self.ex.dry_run
                        and (active or _startup_reconcile or _force_rc)
                        and (_force_rc
                             or now - last_pos_check >= self.cfg.pos_check_interval)):
                    last_pos_check = now
                    api_calls += 1
                    try:
                        # 2026-12-04：同步 HTTP 会阻塞事件循环（权重排队最多
                        # 65 秒），期间收不到 TG 消息 → 漏单。丢到线程里跑。
                        all_pos = await asyncio.to_thread(self.ex.c.get_positions)
                        # 2026-12-08：必须在【查询成功】后才消费首次对账标志。
                        # 放在 try 之前时，首次查询失败（权重爆表/网络错）
                        # 标志就被清掉，之后 active 空 → 永不重试 → 崩溃窗口
                        # 留下的裸仓永远不会被发现。
                        _startup_reconcile = False
                        # 2026-12-09：只能在「查询期间没有新代码重新置位」
                        # 时才清标志。旧版无条件清 False，而 get_positions
                        # 可能排队 65 秒，期间 on_message 开新仓置了 True，
                        # 返回后被误清 → 新仓强制对账丢失，要等3小时才补记。
                        # 消费查询前已有的次数；查询期间新增的保留
                        if getattr(self, "_force_reconcile", 0) >= _force_rc > 0:
                            self._force_reconcile -= _force_rc
                        # 2026-12-04：成功查到持仓 → 重置失败告警计时，
                        # 下次真出问题还能立刻通知。
                        self._pos_check_fail_at = 0.0
                        live = {p["symbol"] for p in all_pos}
                        # 2026-12-08：对账结果必须打出来！以前只在异常（裸仓）
                        # 时打日志，正常时静默 → 用户看到「每5分钟查一次
                        # positionRisk」却不知道查到了什么，误以为在空转。
                        # 现在明确列出：pending 里有哪些、交易所实际有哪些。
                        _only_p = active - live
                        _only_l = live - active
                        log.info("对账结果：pending %d 个%s | 交易所 %d 个%s%s",
                                 len(active),
                                 f"({','.join(sorted(active)[:5])})" if active else "",
                                 len(live),
                                 f"({','.join(sorted(live)[:5])})" if live else "",
                                 (f" | pending多出:{','.join(sorted(_only_p)[:5])}"
                                  if _only_p else ""))
                        # 清理已恢复的：仓位进入 pending 或已平掉 → 移出去重集合，
                        # 这样同一币以后再出现无管理仓时还能告警。
                        self._unmanaged_warned &= (live - active)
                        # 反向对账：交易所有仓、pending 却没有（重启/崩溃窗口导致）。
                        # 这种仓没有任何程序管理，可能连保护单都没有 = 裸仓。
                        # 不擅自补挂（价位无法可靠推断），但必须告警让人介入。
                        for p in all_pos:
                            sym = p["symbol"]
                            if sym in active or sym in self._unmanaged_warned:
                                continue
                            # 2026-12-03：用户确认「一个 bot 一个账户」——
                            # 本账户里交易所有仓而本地无 pending，必然是本 bot
                            # 崩溃/异常残留，必须一律告警，不查挂单、不静默。
                            # （曾短暂加过「有 SL+TP 就当别的 bot 在管」，
                            #   单账户下会漏掉真无管理仓，已撤销。）
                            self._unmanaged_warned.add(sym)
                            self.ex._critical(
                                f"🚨 {sym} 交易所有持仓但本地无 pending（重启/崩溃遗留）\n"
                                f"   {p['side']} {abs(p['amount'])} @ {p['entry']}\n"
                                f"   仓位无程序管理，请手动检查保护单或平仓："
                                f"python main.py positions",
                                key=f"unmanaged_{sym}")
                        for sym in list(active):
                            if sym in live:
                                continue
                            # 刚开的仓可能因 API 延迟查不到，等 2 分钟再判断，
                            # 否则会把还在的仓误判成「已了结」
                            info = self.ex.pending.get(sym) or {}
                            # 2026-12-14：age 必须跨时区算对。
                            # created_at 是 datetime.now() 写的【本机时区】naive
                            # （部署脚本把 VPS 设成 Asia/Shanghai）。若把 naive
                            # 当成 UTC，北京时间机器上 age 恒为 -28800 →
                            # 「age<120」永远成立 → pending 永不清理、盈亏永不
                            # 补记、连亏/日亏熔断全部失效。
                            # 正确做法：naive 按本机时区解释（astimezone()），
                            # 再统一换到 UTC 相减；带 tzinfo 的直接用。
                            try:
                                from datetime import timezone as _tz
                                _ca = datetime.fromisoformat(info.get("created_at", ""))
                                if _ca.tzinfo is None:
                                    _ca = _ca.astimezone()      # 视为本机本地时间
                                age = (datetime.now(_tz.utc)
                                       - _ca.astimezone(_tz.utc)).total_seconds()
                            except Exception:
                                age = 999
                            if age < 120:
                                continue
                            # 多进程防重复记账：如果磁盘 pending 已被别的进程删掉
                            # （如用户 CLI 手动 close 平了这仓），说明那笔已经记过账，
                            # 这里绝不能再用 income 补记，否则连亏翻倍、熔断误触发。
                            if not self.ex.pending.on_disk(sym):
                                log.info("%s 的 pending 已被其它进程处理，跳过巡检补记", sym)
                                self.ex.pending.remove(sym)   # 同步掉内存残留
                                continue
                            log.info("仓位已了结（开仓 %.0f 秒后查无持仓），清理 pending: %s",
                                     age, sym)
                            # 关键：交易所止盈/止损单平掉的仓位不走 Executor.close，
                            # 以前只删 pending 不记盈亏 → 连亏/日亏熔断在这条
                            # 主要离场路径上完全失效，亏损会持续放大。
                            # 用币安 income（已实现盈亏+手续费+资金费）补记这笔净盈亏。
                            try:
                                created_ms = int(datetime.fromisoformat(
                                    info["created_at"]).timestamp() * 1000) - 5000
                            except Exception:
                                created_ms = int((time.time() - max(age, 0)) * 1000) - 5000
                            pnl = self.ex.c.get_realized_pnl(sym, created_ms)
                            bal = self.ex.c.get_balance()
                            # 只有查到真实流水才记（查不到时记 0 会污染胜率/连亏统计）
                            _recorded = False
                            if pnl != 0.0:
                                _key = str(info.get("created_at") or sym)
                                if self.ex.risk.record_trade_once(
                                        _key, pnl, bal["total"],
                                        count_as_loss=not bool(
                                            info.get("cost_exit"))):
                                    _recorded = True
                                    self.ex._alert(
                                    f"📊 {sym} 被交易所止盈/止损平掉，已补记盈亏 "
                                    f"{pnl:+.2f}U（风控熔断统计已更新）")
                            else:
                                log.warning("%s 已了结但未查到已实现盈亏流水，"
                                            "本笔不记入熔断统计", sym)
                            # 2026-12-01：邮件必须无条件发——用户明确要求
                            # 「仓位止盈/止损平掉」就推邮件。以前邮件被
                            # `if pnl != 0.0` 包住，income 查询失败(pnl=0)时
                            # 仓位平了但用户收不到任何通知，完全不知道。
                            if getattr(self.ex, "mailer", None):
                                self.ex._notify_closed_by_exchange(
                                    sym, info.get("direction", ""),
                                    pnl if _recorded else None,
                                    info.get("entry"), info.get("sl"),
                                    info.get("tp"), bal["total"],
                                    info.get("provisional_sl"),
                                    info.get("provisional_tp"))
                            # 2026-12-08：交易所止盈止损平仓也是余额跨档事件，
                            # 以前只有开仓才调 _check_balance，主动平仓也不调，
                            # 这条主要离场路径跨档从不提醒（+2000u 那档永远不报）。
                            try:
                                self.ex._check_balance(
                                    f"交易所止盈/止损平仓 {sym}", bal["total"])
                            except Exception:
                                pass
                            self.ex.pending.remove(sym)
                    except Exception as e:
                        # 连接类错误限流：连不上时不要每轮刷一条
                        # 2026-12-04：这个标志以前每轮 while 都会因「零请求轮」
                        # 走 else 重置 → 5 分钟一次巡检失败就发一封邮件，刷屏。
                        # 改为实例变量 + 30 分钟限流；只有【真正成功查到持仓】
                        # 才重置，「没到巡检时间」的零请求轮不重置。
                        _pcn = getattr(self, "_pos_check_fail_at", 0.0)
                        if now - _pcn >= 1800:
                            self._pos_check_fail_at = now
                            log.warning("巡检查询持仓失败（%s），30分钟内不再重复告警", e)
                            try:
                                self.ex._critical(
                                    f"⚠️ 巡检查询持仓失败：{e}" + chr(10)
                                    + "   暂无法对账/发现裸仓，请检查 API 状态"
                                    + "（30 分钟内不再重复提醒）",
                                    key="pos_check_fail_30m")
                            except Exception:
                                pass
                        pos_check_warned = True
                # 2026-12-04：注意这里只有「本轮真的成功查询过」才重置告警。
                # 原来的 else 在「没到巡检时间」时也重置，导致 5 分钟后
                # 再次失败又发一封。改用查询成功分支里单独重置（见上方
                # all_pos 查询成功后 self._pos_check_fail_at = 0）。

                # 让用户能从日志确认「空闲时没有连币安」
                if api_calls == 0:
                    if not idle_logged:
                        idle_logged = True
                        log.info("空闲巡检：无待管理仓位/改单，本轮零币安请求"
                                 "（只在有信号时才连币安；无信号提醒由 "
                                 "config.yaml 的 no_signal_alert_min 控制，"
                                 "当前 %s）" % getattr(self.cfg,
                                             "no_signal_alert_min", 0))
                else:
                    idle_logged = False
                    log.debug("巡检本轮发出 %d 次币安请求", api_calls)

            except Exception as e:
                log.exception("巡检异常（不影响主流程）: %s", e)
            finally:
                # 2026-12-06：beat 必须在 finally —— 巡检是唯一的心跳来源，
                # 以前 beat 在 try 末尾，中间任何异常（API 超时/字段畸形）
                # 都跳过它 → 120 秒后 /health 报 503，但 TG 监听/下单其实
                # 都正常，造成误报死亡、触发外部重启。
                try:
                    health.beat(stats=str(self.stats),
                                pending=len(self.ex.pending.all()),
                                tg_last_seen=int(
                                    getattr(self, "_last_any_signal_ts", 0) or 0))
                except Exception as e:
                    log.debug("health.beat 异常: %s", e)


# ----------------------------------------------------------------------
async def run_live(cfg: Config, trader: Trader):
    from tg_listener import SessionInvalidError, TgListener, check_ready

    # 2026-11-26：Trader 在 asyncio.run() 之外构造，__init__ 里的 asyncio.Lock
    # 绑定的是「当时的默认 loop」；run_live 跑在 asyncio.run 新建的 loop 里，
    # 两边不是同一个 loop → `async with self._lock` 抛
    # "got Future attached to a different loop"，housekeeping 的持锁段整轮被吞
    # （裸仓对账 / 盈亏补记 / 失败改单重试全部跳过）。
    # 在事件循环已运行的这里重建锁，让 on_message 和 housekeeping 用同一个 loop 的锁。
    trader._lock = asyncio.Lock()

    # 2026-12-14：启动即主动同步币安服务器时间（异步、失败不阻断）。
    # 旧版 _time_offset 只在第一次签名请求时初始化，而 TG 监听更早启动；
    # VPS 时钟偏 >600s 时，启动最初几条正常信号会被误判过期直接丢弃
    # （国外新机器ntp没同步时极常见）。
    try:
        await asyncio.to_thread(
            getattr(trader.ex, "c", None)._sync_time)
    except Exception as _e:
        log.warning("启动时币安时间同步失败（继续启动，靠后续 -1021 兜底）: %s",
                    _e)

    # 2026-12-07：重启后从本地 pending 恢复「最近开仓」上下文。
    # _last_open_sym/_last_open_ts 是内存变量，进程一停就丢；而频道常在
    # 开仓后几分钟才发无币种的止盈止损价位簇，靠它归属。不恢复的话，
    # 重启后这条消息只能靠价位反推（多仓时会落空）→ 仓位停在兜底保护、
    # 后续止盈止损无人操作。这里按 created_at 取最近的仓恢复。
    try:
        _all_p = trader.ex.pending.all() or {}
        # pending 的 key 就是 symbol（add 时以 symbol.upper() 存）
        _recent_key, _recent = "", None
        for _k, _v in _all_p.items():
            if isinstance(_v, dict) and (str(_v.get("created_at") or "")
                                         > str((_recent or {}).get("created_at") or "")):
                _recent_key, _recent = _k, _v
        if _recent_key and _recent:
            trader._last_open_sym = str(_recent_key).upper()
            try:
                from datetime import datetime
                trader._last_open_ts = datetime.fromisoformat(
                    _recent["created_at"]).timestamp()
            except Exception:
                trader._last_open_ts = trader._now()
            print(f"🔄 已从本地状态恢复最近开仓：{trader._last_open_sym} "
                  f"（{len(_all_p)} 个待管理仓位）")
    except Exception as e:
        log.debug("恢复最近开仓上下文失败: %s", e)

    problem = check_ready(cfg.tg_api_id, cfg.tg_api_hash, cfg.tg_channel)
    if problem:
        print(f"❌ {problem}")
        sys.exit(1)

    # session 文件必须真实存在
    sess_file = cfg.tg_session if cfg.tg_session.endswith(".session") else cfg.tg_session + ".session"
    if not os.path.exists(sess_file):
        found = sorted(f for f in os.listdir(".") if f.endswith(".session"))
        print(f"❌ 找不到 session 文件：{sess_file}")
        print(f"   当前目录：{os.getcwd()}")
        if found:
            print(f"   目录里已有的 session：{found}")
            print("   ⚠️ 如果它是另一个频道的登录态，千万不要复用 —— 同一个 auth key")
            print("      在两处使用，Telegram 会判定 AuthKeyDuplicated 并永久作废该 key")
            print(f"   → 请先跑：python tg_login.py（生成独立的 {cfg.tg_session}.session）")
        else:
            print("   目录里没有任何 .session 文件")
            print(f"   → 先跑一次：python tg_login.py（生成 {cfg.tg_session}.session）")
        sys.exit(1)

    listener = TgListener(
        api_id=cfg.tg_api_id,
        api_hash=cfg.tg_api_hash,
        phone=cfg.tg_phone,
        channel=cfg.tg_channel,
        session_path=cfg.tg_session,
        dedup_file=os.path.join(cfg.state_dir, "seen_msgs.json"),
        proxy_url=cfg.tg_proxy,
    )
    # 2026-12-14：把告警出口注入监听器。TgListener 内部的 FloodWait 告警、
    # 「频道撤回开仓消息」提醒都要靠它发邮件；不注入的话这些 _critical 全是空转
    # （getattr(self, "ex", None) 恒为 None，只剩日志，用户看不到）。
    listener.ex = trader.ex
    listener.notifier = getattr(trader.ex, "notify", None)
    # 启动时打印现有持仓（可选，默认关闭以保持启动零请求）
    if cfg.print_positions_on_start:
        try:
            poss = trader.ex.c.get_positions()
            if poss:
                print(f"当前持仓 {len(poss)} 个：")
                for p_ in poss:
                    print(f"  {p_['symbol']:12s} {p_['side']:5s} {abs(p_['amount'])} "
                          f"入场 {p_['entry']} 标记 {p_['mark']} "
                          f"浮盈 {p_['unrealized']:+.2f}U")
            else:
                print("当前无持仓")
            print()
        except Exception as e:
            # 启动连不上币安不影响监听；真正下单时会重试
            log.debug("启动查询持仓失败: %s", e)
    else:
        # 2026-12-08：措辞改准确——启动后 15 秒会对账一次（查持仓），
        # 之后静默期按 pos_check_interval（默认3小时）对账，不是"零请求"。
        _iv = cfg.pos_check_interval
        _iv_s = (f"{_iv // 3600}小时" if _iv >= 3600 and _iv % 3600 == 0
                 else f"{_iv // 60}分钟" if _iv >= 60 else f"{_iv}秒")
        print(f"启动零请求模式：启动后15秒对账1次，之后静默期每{_iv_s}"
              f"对账1次（有信号时随消息实时处理）")
        print()

    health.start(cfg.health_port)
    # 保存引用：create_task 的返回值若没人持有，可能被 GC 回收导致巡检停止
    hk_task = asyncio.create_task(trader.housekeeping())
    try:
        await listener.run(trader.on_message)
    except SessionInvalidError as e:
        # 不打印长栈：用户只需要知道「session 废了 + 怎么修」
        print()
        print("=" * 64)
        print("❌  Telegram 登录态失效，程序已停止（这段时间不会收到信号，也不会下单）")
        print("=" * 64)
        for line in str(e).splitlines():
            print("  " + line)
        print("=" * 64)
        # 2026-12-01：无人值守时 stdout 没人看，必须发邮件告知 bot 已停止，
        # 否则用户以为还在跟单、实际几小时收不到任何信号。
        try:
            if getattr(trader.ex, "mailer", None):
                trader.ex.mailer.send(
                    "【严重】跟单程序已停止：TG 登录态失效",
                    "Telegram session 已失效，程序已退出，"
                    "这段时间不会收到信号也不会下单。" + chr(10)
                    + "请重新登录：python tg_login.py" + chr(10)
                    + str(e))
        except Exception:
            pass
        raise SystemExit(2)
    except Exception as e:
        # 2026-12-03：.session 损坏（sqlite DatabaseError）、api_id 错、连接
        # 重试耗尽等非 session 失效异常，以前直接抛出进程死亡、只留 traceback，
        # 无人值守时用户以为 bot 还在跑、实际几小时收不到信号。
        # 发邮件告知，并用 finally 冲刷队列（见下方 finally）。
        log.exception("TG 监听异常退出: %s", e)
        try:
            if getattr(trader.ex, "mailer", None):
                trader.ex.mailer.send(
                    "【严重】跟单程序异常停止",
                    "Telegram 监听异常退出，程序已停止，"
                    "这段时间不会收到信号也不会下单。" + chr(10)
                    + "请检查日志排查原因，确认后重启。" + chr(10)
                    + str(e))
        except Exception:
            pass
        raise SystemExit(3)
    finally:
        hk_task.cancel()


async def run_fetch(cfg: Config, trader: Trader, limit: int):
    """直接从 TG 拉历史消息，解析并走一遍下单逻辑（dry-run）

    不用手动导出 txt，也能验证 session 是否可用、解析规则对不对。
    """
    from telethon import TelegramClient
    from tg_listener import build_proxy, check_ready, resolve_channel

    problem = check_ready(cfg.tg_api_id, cfg.tg_api_hash, cfg.tg_channel)
    if problem:
        print(f"❌ {problem}")
        sys.exit(1)

    # 清空上次的虚拟持仓，避免影响风控
    trader.ex.dry.clear()
    for s_ in list(trader.ex.pending.all()):
        trader.ex.pending.remove(s_)
    trader.ex.strict_price_check = False

    # 先确认 session 文件真的存在，否则 Telethon 会静默新建空 session
    sess_file = cfg.tg_session if cfg.tg_session.endswith(".session") else cfg.tg_session + ".session"
    if not os.path.exists(sess_file):
        found = sorted(f for f in os.listdir(".") if f.endswith(".session"))
        print(f"❌ 找不到 session 文件：{sess_file}")
        print(f"   当前目录：{os.getcwd()}")
        if found:
            print(f"   目录里已有的 session：{found}")
            print(f"   → 把 .env.bot 里的 TG_SESSION 改成 {found[0][:-len('.session')]}")
        else:
            print("   目录里没有任何 .session 文件，请先把 session 放进来")
        sys.exit(1)
    print(f"session 文件：{sess_file} ({os.path.getsize(sess_file)} 字节)")

    proxy = build_proxy(cfg.tg_proxy)
    if proxy:
        print(f"代理：{proxy['proxy_type']}://{proxy['addr']}:{proxy['port']}")
    client = TelegramClient(
        cfg.tg_session, cfg.tg_api_id, cfg.tg_api_hash,
        proxy=proxy, connection_retries=5, retry_delay=3, timeout=20,
    )
    print("连接 Telegram...")
    await client.connect()
    if await client.is_user_authorized():
        print("session 有效，无需验证码")
    else:
        if not cfg.tg_phone:
            print()
            print("❌ session 未授权，且没配 TG_PHONE，无法登录")
            print(f"   当前工作目录：{os.getcwd()}")
            print(f"   1) 确认 {cfg.tg_session}.session 就在这个目录里")
            print("   2) 或在 .env.bot 填 TG_PHONE=+86... 后重跑（会要求输一次验证码）")
            await client.disconnect()
            sys.exit(1)
        print("session 无效，用手机号重新登录（需要输验证码）...")
        await client.start(phone=cfg.tg_phone)

    me = await client.get_me()
    print(f"已登录：{me.first_name} (@{me.username or '-'})")

    entity = await client.get_entity(resolve_channel(cfg.tg_channel))
    title = getattr(entity, "title", cfg.tg_channel)
    print(f"频道：{title}")

    msgs = await client.get_messages(entity, limit=limit)
    print(f"拉到 {len(msgs)} 条消息，按时间正序解析（dry_run={cfg.dry_run}）\n")

    ok = ign = 0
    for m in reversed(msgs):
        text = (m.message or "").strip()
        if not text:
            continue
        ev = sp.parse(text)
        if ev.kind != sp.IGNORE:
            print(f"[{m.id:>6}] {ev.kind:7s} {ev.symbol or '-':12s} "
                  f"{ev.direction or '-':6s} tp={ev.tp} sl={ev.sl}")
            ok += 1
        else:
            ign += 1
        await trader.on_message(text, m.id)

    print(f"\n解析出信号 {ok} 条，忽略 {ign} 条")
    print(f"完成：处理 {trader.stats['msg']} 条 → 开仓 {trader.stats['open']}，"
          f"改单 {trader.stats['amend']}，移动止损 {trader.stats['trail']}，"
          f"平仓 {trader.stats['close']}，忽略 {trader.stats['ignore']}，"
          f"跳过 {trader.stats['skip']}，失败 {trader.stats['fail']}")
    print("\n" + trader.ex.pending_report())
    await client.disconnect()


async def run_replay(cfg: Config, trader: Trader, path: str,
                     limit: Optional[int], delay: float, msg_interval: float = 60.0,
                     close_on_last: bool = False):
    """回放历史消息，验证解析 + 下单逻辑（不下真单，dry_run 有效）

    msg_interval: 虚拟时钟每条消息推进的秒数（默认 60）。
      回放文件没有时间戳，用固定间隔模拟「消息一条接一条到达」，
      避免把几天消息压缩到几秒、导致 30 秒冷却误触发。
    """
    # 每次回放从干净状态开始，避免上次的虚拟持仓影响风控
    trader.ex.dry.clear()
    for s in list(trader.ex.pending.all()):
        trader.ex.pending.remove(s)
    # 历史价位与当前价必然不匹配，回放时关掉价位校验
    trader.ex.strict_price_check = False

    with open(path, "r", encoding="utf-8") as f:
        text = f.read()

    blocks = [b.strip() for b in text.split("=" * 70) if b.strip()]
    # 2026-12-03：原文件方向不固定（早期导出是倒序，现在的历史文件是正序）。
    # 旧版无条件 reversed() → 正序文件被翻成倒序，回放变成「先看最新消息、
    # 再倒着走」，开平仓顺序全乱、统计完全失真。
    # 改为按首尾时间戳自动判断：只有确实倒序才翻转。
    def _first_ts(_b):
        # 不用 re：trader.py 没 import re。时间戳固定 "[YYYY-MM-DD HH:MM:SS]"
        _i = _b.find("[")
        _j = _b.find("]", _i + 1) if _i >= 0 else -1
        if _i < 0 or _j < 0:
            return ""
        _s = _b[_i + 1:_j]
        return _s if len(_s) >= 19 else ""
    if len(blocks) >= 2:
        _a, _z = _first_ts(blocks[0]), _first_ts(blocks[-1])
        if _a and _z and _a > _z:            # 首晚于尾 = 倒序，翻转
            blocks = list(reversed(blocks))
            print(f"检测到倒序历史文件，已翻转为时间正序（{_z} → {_a}）")
        elif _a and _z:
            print(f"历史文件已是时间正序（{_a} → {_z}），不翻转")
    if limit:
        # 2026-12-03：取【最近】N 条，不是最早 N 条。用户排查「最近这单为什么
        # 没挂上」时需要的是最新的消息；旧版取 blocks[:limit] 在正序文件上
        # 拿到的是 2024 年的头几条，完全没法排查。
        blocks = blocks[-limit:]

    # 离线回放的虚拟权益是 BinanceFutures._off_equity（默认 500U），
    # 不是 Executor.demo_equity（那个只在查询余额抛错时才用）
    _eq = getattr(trader.ex.c, "_off_equity", None) or trader.ex.demo_equity
    # 开启回放专用模拟：虚拟时钟 + TP3 自动平仓
    trader.sim_close = True
    trader.replay_close_on_last = bool(close_on_last)
    trader._vclock_offset = 0.0
    span_min = len(blocks) * msg_interval / 60
    print(f"回放 {len(blocks)} 条消息（dry_run={cfg.dry_run}，"
          f"虚拟权益 {_eq:.0f}U，最多 {cfg.max_open_positions} 仓，"
          f"每仓 {cfg.margin_pct*100:.0f}% 保证金）")
    print(f"虚拟时钟：每条消息间隔 {msg_interval:.0f}s，"
          f"{len(blocks)} 条约跨 {span_min:.0f} 分钟（避免冷却误触发）")
    print("模拟平仓：仓位到 TP3 视为止盈成交、释放仓位槽\n")
    msg_id = 0
    for b in blocks:
        msg_id += 1
        trader._vclock_offset += msg_interval     # 虚拟时钟前进
        # 2026-12-10：剥掉引用标记行 <!--REF id|quote|ref -->，
        # 单独构造 reply_ctx 传给 on_message（走引用优先归属）。
        # 不剥掉会让引用里的币名/方向污染解析（#SOL 现价多 → 误开仓）。
        _reply_ctx = None
        if "<!--REF " in b:
            _lines = b.splitlines()
            _body = []
            for _ln in _lines:
                if _ln.strip().startswith("<!--REF ") and _ln.strip().endswith("-->"):
                    _inner = _ln.strip()[8:-3].strip()   # 去 <!--REF 和 -->
                    _parts = _inner.split("|", 2)
                    if len(_parts) == 3:
                        _reply_ctx = {
                            "reply_to_id": _parts[0].strip(),
                            "quote_text": _parts[1].replace("｜", "|").strip(),
                            "ref_text": _parts[2].replace("｜", "|").strip(),
                        }
                else:
                    _body.append(_ln)
            b = "\n".join(_body)
        ev = sp.parse(b)
        if ev.kind != sp.IGNORE:
            # 只在消息【无币名】时才标🔗（有币名的消息不需要引用归属，
            # 标了会误导成"引用生效了"）
            _uses_ref = bool(_reply_ctx and not ev.symbol and ev.kind in (
                sp.TPSL, sp.TP_HIT, sp.CLOSE, sp.BREAKEVEN, sp.PROFIT_MOVE))
            print(f"[{msg_id:03d}] {ev.kind:7s} {ev.symbol or '-':12s} "
                  f"{ev.direction or '-':6s} tp={ev.tp} sl={ev.sl}"
                  + ("  🔗引用归属" if _uses_ref else ""))
        await trader.on_message(b, msg_id, reply_ctx=_reply_ctx)
        await asyncio.sleep(delay)

    print(f"\n完成：处理 {trader.stats['msg']} 条 → 开仓 {trader.stats['open']}，"
          f"改单 {trader.stats['amend']}，移动止损 {trader.stats['trail']}，"
          f"平仓 {trader.stats['close']}，忽略 {trader.stats['ignore']}，"
          f"跳过 {trader.stats['skip']}，失败 {trader.stats['fail']}")
    print("\n" + trader.ex.pending_report())
    if trader.ex.pending.all():
        print("\u26a0\ufe0f  回放结束时仍有未平虚拟仓位：新策略到末档后继续持有，"
              "回放没有真实成交。\n"
              "    「不平不开新仓」会把后续开仓信号全部跳过；要看完后面逻辑，"
              "加 --replay-close-on-last\n"
              "    （到末档视为止盈成交、释放仓位槽，仅回放用）。")


# ----------------------------------------------------------------------
def main():
    # 开机自启时工作目录是 C:\Windows\System32，必须切回脚本所在目录
    # 否则找不到 config.yaml / .env.bot
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    p = argparse.ArgumentParser(description="TG 频道自动跟单")
    p.add_argument("-c", "--config", default="config.yaml")
    p.add_argument("--live", action="store_true", help="真实下单")
    p.add_argument("--replay", metavar="FILE", help="回放本地历史消息文件")
    p.add_argument("--fetch", type=int, metavar="N", default=None,
                   help="直接从 TG 拉最近 N 条消息并解析（dry-run 验证用）")
    p.add_argument("--limit", type=int, default=None,
                   help="回放最近 N 条（按时间倒着取最新的）")
    p.add_argument("--delay", type=float, default=0.1, help="回放间隔秒")
    p.add_argument("--replay-close-on-last", action="store_true",
                   help="回放时到末档视为止盈成交并释放仓位槽（默认继续持有）")
    p.add_argument("--ignore-open-skip", action="store_true",
                   help="回放时临时关掉「有仓未平不开新仓」，用于排查后续逻辑（实盘无效）")
    p.add_argument("--msg-interval", type=float, default=60.0,
                   help="虚拟时钟：每条消息推进的秒数（默认 60，避免冷却误触发）")
    p.add_argument("--testnet", action="store_true",
                   help="用币安测试网（默认，虚拟资金）")
    p.add_argument("--mainnet", action="store_true",
                   help="切币安主网（真实资金，需配主网 API Key）")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    if args.testnet and args.mainnet:
        print("❌ --testnet 和 --mainnet 不能同时指定")
        sys.exit(1)

    cfg = load_config(args.config)
    if args.mainnet:
        cfg.testnet = False
    elif args.testnet:
        cfg.testnet = True
    if args.live:
        cfg.dry_run = False
    # --fetch 拉的是历史消息，按几小时前的信号在「当前价」开仓毫无意义，
    # 而且会真的把钱亏掉 —— 强制 dry-run（放在横幅之前，避免显示 LIVE 误导）
    if args.fetch and not cfg.dry_run:
        print("⚠️  --fetch 强制使用 DRY-RUN（历史信号不能用来真下单）")
        cfg.dry_run = True
    setup_logging(cfg, args.verbose)
    log.info("启动 版本 %s | 目录 %s", BUILD, os.getcwd())

    print("=" * 64)
    print(f"  版本:   {BUILD}")
    print(f"  环境:   {cfg.env_name}")
    print(f"  地址:   {cfg.base_url}")
    print(f"  模式:   {'DRY-RUN 只打印' if cfg.dry_run else 'LIVE 真实下单'}")
    key = cfg.active_api_key
    print(f"  API Key: {key[:8] + '...' + key[-4:] if key else '未配置'}")
    print(f"  杠杆:   {cfg.leverage}x | 每仓保证金 {cfg.margin_pct*100:.0f}% "
          f"→ 名义 {cfg.margin_pct*cfg.leverage*100:.0f}%")
    print(f"  兜底:   SL {cfg.provisional_sl_pct}% / TP {cfg.provisional_tp_pct}%")
    # 告警通道状态：主网无人值守时邮件是最后一道防线，必须启动时就可见。
    # 以前漏配 SMTP 时 _critical 会静默跳过邮件，用户以为有告警其实一封都收不到。
    mail_ok = bool(cfg.smtp_server and cfg.smtp_user
                   and cfg.smtp_password and cfg.smtp_to)
    tg_ok = bool(cfg.tg_token and cfg.tg_chat_id)
    print(f"  告警:   邮件{'✅已配' if mail_ok else '❌未配置(收不到告警!)'} / "
          f"TG{'✅已配' if tg_ok else '❌未配置'}")
    print("=" * 64)

    if not cfg.testnet:
        print("\n⚠️  主网模式：所有下单都是真实资金，请确认配置无误")
        if not mail_ok:
            print("⚠️  警告：告警邮件未配置！裸仓/平仓失败时你不会收到任何邮件，"
                  "请补配 .env.bot 的 SMTP_*")
        if not cfg.has_active_keys:
            print(f"❌ {cfg.missing_key_hint()}")
            sys.exit(1)
        if cfg.dry_run:
            print("   （当前是 DRY-RUN，只打印不会真下单）")
    print()

    # 回放强制离线：不连币安，避免反复测试把 IP 权重打爆（418 封禁）
    offline = bool(args.replay)
    client, risk, executor, notifier = build(cfg, offline=offline, replay_state=bool(args.replay or args.fetch))
    trader = Trader(cfg, executor, notifier)

    # 启动时推一条 TG（含版本号）：主网无人值守时，光看 TG 就知道
    # 「这台机器跑的是哪一版」，不用远程翻日志
    if notifier and not args.replay:
        try:
            notifier.send(f"🤖 跟单程序已启动 | 版本 {BUILD}\n"
                          f"环境: {cfg.env_name} | "
                          f"模式: {'DRY-RUN' if cfg.dry_run else 'LIVE'} | "
                          f"每仓 {cfg.margin_pct*100:.0f}% x {cfg.leverage}")
        except Exception as e:
            log.warning("启动通知发送失败: %s", e)

    try:
        if args.fetch:
            asyncio.run(run_fetch(cfg, trader, args.fetch))
        elif args.replay:
            if args.ignore_open_skip:
                cfg.skip_new_if_position_open = False
                print("\u26a0\ufe0f  已关闭「有仓未平不开新仓」，仅用于回放排查\n")
            asyncio.run(run_replay(cfg, trader, args.replay, args.limit, args.delay,
                                   args.msg_interval, args.replay_close_on_last))
        else:
            asyncio.run(run_live(cfg, trader))
    except KeyboardInterrupt:
        print("\n已退出")
        try:
            notifier.send("🛑 跟单程序已停止")
        except Exception:
            pass
    finally:
        # 2026-12-01：冲刷必须在 finally——以前只在 KeyboardInterrupt 分支，
        # SessionInvalidError（TG session 失效，无人值守最常见）走 SystemExit(2)，
        # 队列里的开仓/告警邮件全丢，而那时恰恰最需要通知用户 bot 挂了。
        try:
            if getattr(executor, "mailer", None):
                executor.mailer.flush(timeout=8.0)
        except Exception as e:
            log.warning("退出时冲刷邮件失败: %s", e)


if __name__ == "__main__":
    main()
