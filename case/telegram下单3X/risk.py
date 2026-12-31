"""
风控模块

职责：在真正下单之前，把不该发生的交易挡在门外。
风控失败一律抛 RiskRejected，调用方捕获后跳过该信号并告警。

两个维度同时管控：
  名义敞口  notional / equity       ← 决定盈亏幅度
  保证金占用 margin / equity        ← 决定能否再开仓、离强平多远
"""
import json
import logging
import os
from dataclasses import dataclass, asdict
from datetime import date
from typing import Dict, List, Optional

log = logging.getLogger(__name__)


class RiskRejected(Exception):
    """风控拒单"""


@dataclass
class RiskLimits:
    max_leverage: int = 3                    # 杠杆上限
    max_position_pct: float = 1.00           # 单笔名义敞口上限（占权益）
    max_margin_pct: float = 0.50             # 单笔保证金占用上限（占权益）
    max_total_margin_pct: float = 0.95       # 全部持仓保证金合计上限
    max_open_positions: int = 2              # 最多同时持仓数
    max_symbol_exposure_pct: float = 1.00    # 单币种累计名义敞口上限
    daily_loss_limit_pct: float = 0.05       # 当日亏损熔断
    max_consecutive_losses: int = 3          # 连亏熔断
    min_order_notional: float = 5.0          # 币安合约最小名义
    allowed_symbols: Optional[List[str]] = None


@dataclass
class DailyStats:
    day: str = ""
    realized_pnl: float = 0.0
    trades: int = 0
    wins: int = 0
    losses: int = 0
    consecutive_losses: int = 0
    start_equity: float = 0.0
    halted: bool = False
    halt_reason: str = ""
    # 2026-12-22：熔断触发日期（YYYY-MM-DD）。用户口径「当天+隔天休整，
    # 后天自动恢复」。空值=旧格式历史熔断（视为休整期已满，自动恢复）；
    # "manual"=状态文件损坏的 fail-closed，永不自动恢复，必须人工 resume。
    halt_date: str = ""


class RiskManager:
    # 2026-12-25 用户口径：成本附近小亏不算亏损熔断（不计连亏/胜场，
    # 但 realized_pnl/trades 照记，日亏熔断仍按权益口径照常检查）。
    # 按「亏损占平仓后权益 ≤0.5%」判定，与成本损保本 0.5% 同口径；
    # 三处记账路径统一走 record_trade，无需各自传参。
    NEAR_COST_LOSS_PCT = 0.5
    def __init__(self, limits: RiskLimits, state_file: str = "state/daily_stats.json"):
        self.limits = limits
        self.state_file = state_file
        self.stats = self._load()
        # 2026-12-04：巡检(to_thread) 与 on_message 的 close 可能同时调用
        # record_trade_once —— check-then-act 无锁会双记同一笔（连亏翻倍、
        # 熔断误触发）。用线程锁把整个「检查+记账+登记key」串行化。
        import threading
        self._trade_lock = threading.Lock()
        # 2026-12-09：从 state.json 恢复已记账 key。重启后内存 _accounted
        # 全空，若 pending 还在（崩在记账后、删pending前），巡检会再记一笔
        # → 连亏翻倍、熔断误触发。key 必须持久化。
        self._accounted: set = set()
        try:
            if os.path.exists(self.state_file):
                with open(self.state_file, "r", encoding="utf-8") as f:
                    _d = json.load(f)
                for _k in _d.get("accounted", []) or []:
                    if isinstance(_k, str):
                        self._accounted.add(_k)
        except Exception:
            pass
        # 2026-12-22：启动即做一次跨日处理（熔断休整判定 + 落盘）。
        # 必须在 _accounted 加载之后，否则恢复时 _save 会用空 key 覆盖磁盘。
        self._ensure_today()

    # ---------------- 持久化 ----------------
    def _load(self) -> DailyStats:
        today = date.today().isoformat()
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    d = json.load(f)
                st = DailyStats(**{k: v for k, v in d.items()
                                   if k in DailyStats.__dataclass_fields__})
                if st.day != today:
                    # 2026-12-22：跨日只把原始状态（含 halt_date）读进来，
                    # 熔断休整判定统一交给 __init__ 之后调用的 _ensure_today()
                    # 处理并落盘 —— 避免两处各判一次、其中一处忘了写盘。
                    return st
                return st
            except Exception as e:
                # 2026-12-01：状态文件损坏 → 熔断状态丢失 → 重启后可绕过风控
                # 继续开仓。备份坏文件（便于人工核对），并升级为 error 告警。
                log.error("❌ 风控状态文件损坏（%s）。已备份为 .corrupt，"
                          "并按【熔断】处理（不再从零统计），"
                          "核对后执行 main.py resume --yes 解除", e)
                try:
                    os.replace(self.state_file, self.state_file + ".corrupt")
                except Exception:
                    pass
                # 2026-12-14：损坏时【默认熔断】而不是从零开始。
                # 文件损坏说明我们不知道之前连亏几笔、当天亏了多少，
                # 拿一个干净的统计继续开仓 = 在未知风险下用真钱下注。
                # 主网必须 fail-closed：停下等人确认，再 resume 解除。
                return DailyStats(
                    day=today, halted=True,
                    halt_reason="风控状态文件损坏，无法确认连亏/日亏，"
                                "请核对后执行 main.py resume --yes",
                    halt_date="manual")   # 损坏 fail-closed 永不自动恢复
        # 首次运行（文件不存在）：干净的当日统计，不是熔断
        return DailyStats(day=today)

    def _save(self):
        d = os.path.dirname(self.state_file)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = self.state_file + ".tmp"
        # 2026-12-05：写盘失败不能冒泡。record_trade_once 是「先记账成功
        # 再登记 key」，若 _save 抛异常，key 不登记 → 下次重试同一笔会
        # 重复记账。内存统计已经更新，这里吞异常+error 告警即可。
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                _out = asdict(self.stats)
                # 只留最近 500 个 key（按 created_at 字符串排序，时间戳前缀
                # 天然有序），防止 state.json 无限增长。500 笔远超任何
                # 合理的历史窗口，且崩溃重启去重只需最近几笔。
                _keys = sorted(getattr(self, "_accounted", set()))[-500:]
                _out["accounted"] = _keys
                json.dump(_out, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_file)
        except Exception as e:
            log.error("❌ 风控状态写盘失败（磁盘满？）：%s。"
                      "本进程统计已更新，但重启后会丢失，请立即处理！", e)

    # ---------------- 跨日 ----------------
    def _rest_days_passed(self, halt_date: str, today: str) -> bool:
        """熔断休整期是否已满（用户 2026-12-22 口径：当天+隔天休整，后天恢复）。

        - halt_date 为空（旧格式历史熔断，如 tg2 12-18 那次）：视为已满，
          立即恢复，避免像 tg2 那样停摆好几天没人知道要 resume。
        - halt_date="manual"：状态文件损坏的 fail-closed，永不自动恢复。
        - 正常日期：today - halt_date >= 2 天才恢复（当天=0、隔天=1 都不恢复）。
        """
        if not halt_date or halt_date == "manual":
            return halt_date == ""   # 旧格式恢复；manual 永不自动恢复
        try:
            d0 = date.fromisoformat(halt_date)
            d1 = date.fromisoformat(today)
            return (d1 - d0).days >= 2
        except Exception:
            # 日期格式异常：保守起见按「休整期已满」处理，避免永久卡死
            return True

    def _ensure_today(self):
        """跨日重置日内统计；熔断按「当天+隔天休整、后天自动恢复」处理。

        2026-11-25：以前跨日直接换新对象把 halted 清掉 → 熔断被静默绕过。
        2026-12-22：用户明确改成「当天+隔天不下单、后天恢复」，所以这里
        不再无条件保留，而是按 halt_date 判断休整期：已满则自动恢复，
        未满则保留熔断状态与触发日。
        """
        today = date.today().isoformat()
        if self.stats.day != today:
            was_halted = self.stats.halted
            reason = self.stats.halt_reason
            hd = getattr(self.stats, "halt_date", "") or ""
            if was_halted and self._rest_days_passed(hd, today):
                log.info("✅ 熔断休整期已满（触发日 %s，今日 %s），"
                         "自动恢复下单，连亏计数清零",
                         hd or "旧格式", today)
                self.stats = DailyStats(day=today)
                self._halt_logged = False
                self._save()
                return
            log.info("跨日重置日内统计：%s → %s（熔断状态%s保留，连亏清零，触发日 %s）",
                     self.stats.day or "-", today,
                     "继续" if was_halted else "正常", hd or "-")
            self.stats = DailyStats(day=today)
            # 2026-12-26：连亏计数按【当日】统计，跨日清零，不把几天前的
            # 历史亏损累积到今天触发熔断。实际案例：tg1 12-20 OUSDT -11.26U
            # 连亏1，12-21~23 无真亏损，12-24 仅一笔 ONDOUSDT -0.16U 成本附近
            # 小亏，旧逻辑跨日保留 consec=1 → 误判「连亏2笔」熔断停摆一天。
            # 熔断状态本身仍是账户级保护，休整期未满时照常保留（含触发日），
            # 不被跨日绕过；只是连亏计数重新从 0 开始。
            self.stats.halted = was_halted
            self.stats.halt_reason = reason
            self.stats.halt_date = hd
            self._save()

    def _reload_from_disk(self):
        """写盘前重读磁盘：CLI 与常驻进程各持一份内存副本，谁后写谁全量覆盖。
        以前 CLI 手动平仓记的一笔，会被常驻进程下次 _save 冲掉（统计丢失、
        熔断少算）。这里在同一天内用磁盘最新值覆盖内存，让两边的累加值
        都基于最新基数。所有改 stats 的方法都即时 _save，磁盘始终最新。
        """
        try:
            if not os.path.exists(self.state_file):
                return
            with open(self.state_file, "r", encoding="utf-8") as f:
                d = json.load(f)
            st = DailyStats(**{k: v for k, v in d.items()
                               if k in DailyStats.__dataclass_fields__})
            # 只在同一天才覆盖：跨日的磁盘值是旧基数，不能拿来冲掉今天
            if st.day == date.today().isoformat():
                self.stats = st
            # 2026-12-09：同步磁盘上的已记账 key（CLI 进程记的账，常驻
            # 进程必须知道，否则同一笔会重复记账）。取并集，不丢本进程的。
            _disk_keys = d.get("accounted", []) or []
            if _disk_keys:
                if not hasattr(self, "_accounted"):
                    self._accounted = set()
                self._accounted.update(k for k in _disk_keys
                                       if isinstance(k, str))
        except Exception as e:
            log.debug("重读风控状态失败（继续用内存值）: %s", e)

    # ---------------- 记录 ----------------
    def record_trade(self, pnl: float, equity_after: float,
                     count_as_loss: bool = True):
        """记录一笔平仓盈亏。

        2026-12-11：count_as_loss=False 用于「频道发过成本损信号」的仓位——
        用户口径：成本损（保本离场）不算亏损，不进连亏计数。
        2026-12-25：补「成本附近小亏」按实际亏损幅度判定——
        亏损占平仓后权益 ≤ NEAR_COST_LOSS_PCT(0.5%) 时，即使频道没发过
        成本损词，也算成本附近保本离场，不进连亏/胜场（如 ONDOUSDT
        开仓 0.1665→平仓 0.1657，亏 0.16U/103U=0.16%，不该触发熔断）。
        注意 realized_pnl / trades 仍然照记，只是不动连亏计数，
        避免日亏统计失真；也不清零已有连亏（平局不改变连亏状态）。
        """
        self._reload_from_disk()
        self._ensure_today()
        # 当日首笔如果是「亏损平仓」（如隔夜仓被止盈止损单平掉），
        # set_start_equity 还没被调用过、start_equity=0，日亏熔断会被跳过。
        # 用「平仓后权益 - 本笔盈亏」反推这笔交易前的权益作为当日基线。
        if self.stats.start_equity <= 0:
            self.stats.start_equity = max(0.0, equity_after - pnl)
        self.stats.trades += 1
        self.stats.realized_pnl += pnl
        # 成本附近小亏：按实际亏损占权益比例判定，与频道是否发过成本损词无关
        _near_cost = (pnl < 0 and equity_after > 0
                      and abs(pnl) / equity_after * 100
                      <= self.NEAR_COST_LOSS_PCT)
        if not count_as_loss or _near_cost:
            log.info("成本附近/成本损平仓 %+.2fU（占权益 %.2f%%）："
                     "记入盈亏但不计入连亏/胜场",
                     pnl, (abs(pnl) / equity_after * 100) if equity_after > 0 else 0.0)
        elif pnl > 0:
            self.stats.wins += 1
            self.stats.consecutive_losses = 0
        elif pnl < 0:
            self.stats.losses += 1
            self.stats.consecutive_losses += 1
        # 2026-12-03：日亏熔断必须在【每笔】记账后检查，不能只在 pnl<0 时查。
        # 场景：当日已亏 15%，平一笔小盈利后权益仍是 -15%——旧代码走
        # pnl>0 分支跳过 _check_halt，熔断迟迟不触发。连亏检查本身只在
        # pnl<0 时有意义（consecutive_losses 只在亏损时增），但日亏用当前
        # 权益与 start_equity 比，任何一笔平仓后都该复核。
        self._check_halt(equity_after)
        self._save()

    def record_trade_once(self, key: str, pnl: float, equity_after: float,
                          count_as_loss: bool = True) -> bool:
        """按仓位唯一标识记账，同一笔仓位无论从 close 还是巡检触发只记一次。

        2026-11-29：巡检和 close 并发时，两边都看到 pending 存在、都调用
        record_trade → 连亏计数翻倍、熔断误触发。用开仓时间(created_at)作 key，
        进程内去重；跨进程场景由 PendingStore.on_disk 检查覆盖。
        返回 True 表示这次真的记了账。
        """
        with self._trade_lock:
            if not hasattr(self, "_accounted"):
                self._accounted = set()
            if key in self._accounted:
                return False
            # 2026-12-01：必须先记账成功再登记 key。以前先 add(key) 再
            # record_trade，若 record_trade 抛异常（磁盘满），key 已登记 →
            # 之后重试直接返回 False，盈亏永久丢失。
            self.record_trade(pnl, equity_after,
                              count_as_loss=count_as_loss)
            self._accounted.add(key)
            # 2026-12-09：key 登记后必须落盘，否则重启丢失 → 重复记账。
            # record_trade 内部已 _save 过一次（含统计），这里再存一次把 key 带上。
            self._save()
            return True

    def set_start_equity(self, equity: float):
        if self.stats.start_equity <= 0:
            self.stats.start_equity = equity
            self._save()

    def _check_halt(self, equity: float):
        lim = self.limits
        if self.stats.consecutive_losses >= lim.max_consecutive_losses:
            self.stats.halted = True
            self.stats.halt_reason = f"连亏 {self.stats.consecutive_losses} 笔"
            # 2026-12-22：记录触发日，供「当天+隔天休整、后天自动恢复」判定
            if not self.stats.halt_date:
                self.stats.halt_date = date.today().isoformat()
        if self.stats.start_equity > 0:
            dd = (equity - self.stats.start_equity) / self.stats.start_equity
            if dd <= -lim.daily_loss_limit_pct:
                self.stats.halted = True
                self.stats.halt_reason = f"当日回撤 {dd*100:.1f}% 触及上限"
                if not self.stats.halt_date:
                    self.stats.halt_date = date.today().isoformat()
        if self.stats.halted:
            # 2026-12-14：熔断后 bot 会静默拒掉所有开仓信号——用户日志里
            # 只看到「风控拒单」，不知道要手动 resume，以为 bot 坏了。
            # 触发时打一次带明确操作指引的日志（只在新触发时打，避免刷屏）。
            if not getattr(self, "_halt_logged", False):
                log.error("=" * 64)
                log.error("⛔ 风控熔断：%s —— 所有新开仓将被拒绝",
                          self.stats.halt_reason)
                log.error("   今天 + 隔天休整不下单，后天（第3天）自动恢复；")
                log.error("   想提前恢复：cd <bot目录> && ./venv/bin/python main.py resume --yes")
                log.error("=" * 64)
                self._halt_logged = True

    def resume(self):
        """人工解除熔断（现在熔断也会在「后天」自动恢复，此命令用于提前解除）"""
        self.stats.halted = False
        self.stats.halt_reason = ""
        self.stats.consecutive_losses = 0
        self.stats.halt_date = ""
        self._halt_logged = False   # 下次再熔断时重新打操作指引
        self._save()

    # ---------------- 校验 ----------------
    def check_open(
        self,
        symbol: str,
        notional: float,
        margin: float,
        equity: float,
        leverage: int,
        open_positions: List[Dict],
        available: Optional[float] = None,
    ):
        """开仓前校验。全部通过才返回，否则抛 RiskRejected。

        2026-12-31：删掉未使用的 light 参数——轻仓是否占槽位由
        open_positions 里的 _light 标记决定（见下方「轻仓不占 2 仓槽位」），
        不需要调用方再传一遍，避免两处口径不一致。
        """
        # 2026-12-03：开仓前必须重载磁盘状态。CLI 手动平仓记的一笔可能触发
        # 熔断并写盘，常驻进程内存里的 halted 还是 False → 继续下单，
        # 风控被跨进程绕过。record_trade 早就重载了，这里漏了。
        self._reload_from_disk()
        self._ensure_today()
        lim = self.limits
        symbol = symbol.upper()

        if self.stats.halted:
            raise RiskRejected(f"已熔断：{self.stats.halt_reason}")

        if leverage > lim.max_leverage:
            raise RiskRejected(f"杠杆 {leverage}x 超过上限 {lim.max_leverage}x")

        if lim.allowed_symbols and symbol not in lim.allowed_symbols:
            raise RiskRejected(f"{symbol} 不在白名单内")

        if equity <= 0:
            raise RiskRejected("账户权益为 0，无法开仓")

        if notional < lim.min_order_notional:
            raise RiskRejected(
                f"名义价值 {notional:.2f}U 低于最小 {lim.min_order_notional}U")

        # 单笔名义敞口
        pct = notional / equity
        if pct > lim.max_position_pct + 1e-9:
            raise RiskRejected(
                f"单笔名义敞口 {pct*100:.1f}% 超过上限 {lim.max_position_pct*100:.0f}%")

        # 单笔保证金占用
        mpct = margin / equity
        if mpct > lim.max_margin_pct + 1e-9:
            raise RiskRejected(
                f"单笔保证金 {mpct*100:.1f}% 超过上限 {lim.max_margin_pct*100:.0f}%")

        # 持仓数量：轻仓不占 2 仓槽位（用户 2026-12-18 口径）
        # 轻仓仍真实占用保证金，因此只从「槽位数」里排除，不改保证金/敞口校验。
        _slot_positions = [p for p in open_positions if not p.get("_light")]
        _slot_used = len(_slot_positions)
        if _slot_used >= lim.max_open_positions:
            _light_n = len(open_positions) - _slot_used
            raise RiskRejected(
                f"常规持仓数 {_slot_used} 已达上限 {lim.max_open_positions}"
                + (f"（另有 {_light_n} 笔轻仓不占槽位）" if _light_n else ""))

        if any(p["symbol"] == symbol for p in open_positions):
            raise RiskRejected(f"{symbol} 已有持仓，不重复开仓")

        # 单币种累计名义敞口（同 symbol 已在上面拦截，这里防同一标的的不同写法）
        same = sum(abs(p["amount"] * p["mark"]) for p in open_positions
                   if p["symbol"] == symbol)
        if (same + notional) / equity > lim.max_symbol_exposure_pct + 1e-9:
            raise RiskRejected(
                f"{symbol} 累计敞口超过 {lim.max_symbol_exposure_pct*100:.0f}%")

        # 总保证金占用 —— 这条最关键，防止开满仓后无法承受浮亏
        # 优先用币安真实 available 反推已占用，口径与 executor 下调保证金时一致。
        # 否则（如全仓 BTC 单）估算占用与真实 available 差几十 U，
        # 会出现「executor 已按真实 available 下调、风控却仍判超 100%」的误拒。
        if available is not None:
            used_margin = max(0.0, equity - float(available))
        else:
            used_margin = 0.0
            for p in open_positions:
                lev = max(1, int(p.get("leverage", 1)))
                # 2026-12-01：用开仓价(entry)算已占用保证金，不能用 mark。
                # 保证金是按开仓价锁定的；用 mark 会在浮盈时把名义价值算大、
                # 占用虚高 → 第一仓赚钱时反而开不了第二仓（漏单）。
                _px = float(p.get("entry") or p.get("mark") or 0)
                used_margin += abs(p["amount"] * _px) / lev
        total_margin_pct = (used_margin + margin) / equity
        # 2026-12-03：留 0.5% 手续费/滑点余量。用户配置 49%×2 仓 = 98%，
        # 理论上刚好卡满；但第一仓成交后付过 taker 手续费（+浮亏），当前
        # 权益变小，两仓合计必然 >98% → 第二仓 100% 被拒、2 仓配置形同失效，
        # 报错还自相矛盾（「98.0% 超过 98%」）。0.5% 余量约 5U/1000U，
        # 对爆仓距离影响可忽略，换来 2 仓能正常开出来。
        if total_margin_pct > lim.max_total_margin_pct + 0.005:
            raise RiskRejected(
                f"总保证金占用将达 {total_margin_pct*100:.2f}%，"
                f"超过上限 {lim.max_total_margin_pct*100:.1f}%"
                f"（已用 {used_margin/equity*100:.1f}%）")

    def summary(self) -> str:
        s = self.stats
        wr = (s.wins / s.trades * 100) if s.trades else 0.0
        return (f"今日 {s.trades} 笔 | 盈{s.wins} 亏{s.losses} | 胜率 {wr:.0f}% | "
                f"已实现 {s.realized_pnl:+.2f}U | 连亏 {s.consecutive_losses} | "
                f"{'熔断中: ' + s.halt_reason if s.halted else '正常'}")
