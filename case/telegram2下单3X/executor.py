"""
下单执行器

两阶段保护流程（对应频道「先发方向、1-2 分钟后再发止盈止损」的节奏）：

  阶段 1  收到「现价空 #XXX」→ 立即市价开仓
          同时挂 7% 止盈 + 7% 止损（兜底，双向都有保护）
  阶段 2  收到「止盈：xxx 止损：xxx」→ 撤掉兜底单，挂真实止盈止损

仓位口径（两种，二选一）：
  margin_pct   保证金占权益比例   ← 推荐，直观："这笔拿 50% 的钱做保证金"
  position_pct 名义价值占权益比例 ← 兼容旧用法
  实际名义 = margin_pct × equity × leverage

核心保证：
1. 幂等 —— 同一个信号重复调用不会重复开仓（client_order_id 由信号内容派生）
2. 任何时刻都有交易所条件单在保护仓位，不留裸仓
3. 滚仓仓位基于「账户实际权益」计算，不依赖内存变量，进程重启不跑偏
"""
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from binance_futures import BinanceError, BinanceFutures
from risk import RiskManager, RiskRejected

log = logging.getLogger(__name__)


@dataclass
class Signal:
    """一个交易信号

    tp1 / sl 都为空 → 走「兜底模式」：挂 provisional_sl_pct / provisional_tp_pct
    任意一个缺失   → 也走兜底模式（缺的那个用兜底百分比补）
    """
    symbol: str
    direction: str                      # long / short
    entry: Optional[float] = None       # 参考入场价（None = 用标记价）
    tp1: Optional[float] = None         # 止盈价（可后补）
    sl: Optional[float] = None          # 止损价（可后补）
    leverage: int = 3
    margin_pct: Optional[float] = None  # 保证金占权益（优先使用）
    position_pct: float = 0.10          # 名义占权益（margin_pct 为空时用）
    signal_id: str = ""
    # 2026-12-18：轻仓单标记——10% 保证金，且不占 max_open_positions 的 2 个槽位
    light: bool = False
    # 开仓信号自带的全部止盈目标（TP1/TP2/TP3），后续移动止损要用
    tp_all: List[float] = field(default_factory=list)
    # 挂单计划进场区间（2027-01-01 限价跟单，告警展示/落盘排查用）
    entry_low: Optional[float] = None
    entry_high: Optional[float] = None
    # 兜底保护（双向）
    provisional_sl_pct: float = 5.0
    provisional_tp_pct: float = 7.0

    def __post_init__(self):
        # 手动 CLI / batch 不给 --id 时，signal_id 会是空字符串。
        # _coid() 会退化成 "symbol|direction|None|None|None"，
        # 同一个币同方向每次开仓都拿到同一个 clientOrderId →
        # 第二笔被币安 -4116 当重复单，get_order 返回上一笔的成交，
        # 程序会误以为开仓成功并挂错数量的保护单。
        # 没显式给 id 就自动生成一个唯一 id（相当于放弃幂等保护）
        if not self.signal_id:
            self.signal_id = f"auto-{int(time.time() * 1000)}-{os.urandom(2).hex()}"

    @property
    def has_real_protection(self) -> bool:
        return self.tp1 is not None and self.sl is not None


@dataclass
class OrderResult:
    ok: bool
    symbol: str
    direction: str
    qty: float = 0.0
    avg_price: float = 0.0
    notional: float = 0.0
    margin: float = 0.0
    sl_order_id: str = ""
    tp_order_id: str = ""
    error: str = ""
    dry_run: bool = False
    provisional: bool = False


def _coid(prefix: str, sig: Signal) -> str:
    """生成幂等 clientOrderId。币安要求 <36 字符，只允许 .A-Za-z0-9_-"""
    seed = f"{sig.symbol}|{sig.direction}|{sig.signal_id or sig.entry}|{sig.sl}|{sig.tp1}"
    h = hashlib.md5(seed.encode()).hexdigest()[:20]
    return f"{prefix}{h}"


def _coid_info(prefix: str, sym: str, direction: str, seed) -> str:
    """挂单链路专用的幂等 clientOrderId：没有 Signal 对象时用 pending 字段造"""
    h = hashlib.md5(f"{sym}|{direction}|{seed}".encode()).hexdigest()[:20]
    return f"{prefix}{h}"


def _num(v) -> float:
    """严格解析币安返回的数值：'0' / '' / None / 非法值统一返回 0.0

    不能写 float(x or default)：'0' 是真值，会被当成 0.0 而不走 default，
    反过来 float(0 or qty) 又会把「没成交」误判成「全部成交」
    """
    try:
        f = float(v)
        return f if f > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


class PendingStore:
    """记录「只有兜底保护、等待真实止盈止损」的仓位，进程重启后可查"""

    def __init__(self, path: str):
        self.path = path
        self._data: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                # 文件合法 JSON 但类型错（[]/null/值非 dict）会让 stale()/all()
                # 抛 AttributeError，housekeeping 每轮在首行中断 → 全部管理失效。
                # 这里校验类型，非法就当空并备份原文件，避免静默停摆。
                if not isinstance(data, dict):
                    raise ValueError(f"pending 结构非法（{type(data).__name__}）")
                # 2026-12-07：逐条过滤坏记录，不再因一条 null 丢掉全部仓位。
                # 旧版 any(非dict) → 整个文件判非法 → _data={} → 所有仓位
                # 失去保护/盈亏补记，且不会再被发现（裸仓）。
                _bad = [k for k, v in data.items() if not isinstance(v, dict)]
                if _bad:
                    log.error("pending 有 %d 条非法记录（%s），已跳过；"
                              "其余 %d 条正常加载", len(_bad), _bad[:5],
                              len(data) - len(_bad))
                self._data = {k: v for k, v in data.items()
                              if isinstance(v, dict)}
            except Exception as e:
                log.warning("读取 pending 状态失败: %s，按空状态启动", e)
                try:
                    os.replace(self.path, self.path + ".corrupt")
                except Exception:
                    pass
                self._data = {}

    def _save(self):
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        # 2026-11-29：多进程（常驻 + CLI）各自持有启动时的旧快照，后写者会
        # 整文件覆盖先写者新增的 symbol（如 CLI 手动开仓的 AAA 被常驻的 BBB 覆盖）。
        # 写之前重新读盘，把「磁盘有、我内存没有」的 symbol 合并进来；再用
        # 文件锁串行化 read-modify-write，避免两进程同时合并丢数据。
        lock_path = self.path + ".lock"
        try:
            with open(lock_path, "a+") as lf:
                if os.path.getsize(lock_path) == 0:
                    lf.write("0")
        except Exception:
            lock_path = ""
        acquired = None
        if lock_path:
            # 2026-12-22：原来只有 msvcrt（Windows）锁 —— VPS 是 Linux，
            # import msvcrt 直接失败 → 跨进程完全无锁 → 常驻 bot 与 CLI
            # 同时写 pending 会整文件覆盖丢仓位。共享权重账本早已用
            # _FileLock 做了 msvcrt/fcntl 双平台，这里复用同一实现。
            try:
                from binance_futures import _FileLock
                acquired = _FileLock.acquire(lock_path)
            except Exception:
                acquired = None
        try:
            # 注意：不在这里从磁盘合并——回放/多进程下会把已清理的旧仓重新
            # 合并回来，导致 pending 无限累积（28个）、平掉的仓被当成还在。
            # 文件锁已保证 read-modify-write 串行；快照新鲜度由 add/remove
            # 操作前的显式 reload 负责。
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self._data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.path)
            except Exception as e:
                # 2026-12-05：写盘失败（磁盘满/权限）绝不能冒泡到 open() ——
                # 真实仓位已开、保护单已挂，若这里抛异常，open() 宽 except
                # 会返回「开仓失败」，bot 认为无仓 = 裸仓还不知道。
                # 内存状态保留（本进程仍知道有仓），打 error 让运维发现。
                log.error("❌ pending 状态写盘失败（磁盘满？）：%s。"
                          "本进程内存状态仍在，但重启后会丢失，请立即处理！", e)
        finally:
            if acquired is not None:
                try:
                    acquired.release()   # _FileLock 按平台自动解锁（msvcrt/fcntl）
                except Exception:
                    pass

    def _merge_from_disk(self):
        """合并磁盘上「我内存没有」的 symbol（跨进程快照新鲜度）。

        2026-12-03：_save 注释说「显式 reload 负责」但一直没实现 →
        CLI 手动开的仓会被常驻进程下次 add 整文件覆盖。
        只补新增项、不恢复内存已删的（避免把平掉的仓复活）。
        """
        try:
            if not os.path.exists(self.path):
                return
            with open(self.path, "r", encoding="utf-8") as f:
                disk = json.load(f)
            if not isinstance(disk, dict):
                return
            for k, v in disk.items():
                if isinstance(v, dict) and k not in self._data:
                    self._data[k] = v
        except Exception:
            pass

    def add(self, symbol: str, info: Dict[str, Any]):
        self._merge_from_disk()
        # 2026-11-24：amend 改单会再次 add 覆盖。以前每次都刷新 created_at，
        # 导致「开仓后 N 分钟未收到真实止盈止损」的告警计时被改单重置（反复
        # amend 就永远不告警），也让「仓位年龄」判断失真。改为保留首次创建时间。
        key = symbol.upper()
        prev = self._data.get(key) or {}
        # 2026-12-03：status=provisional 是「刚开仓、还没收到真实 TPSL」，
        # 一定是新仓。如果沿用 prev 的 created_at，同币平仓后旧 pending 还没
        # 被巡检清掉就又开一仓 → 新仓继承旧仓时间戳 → record_trade_once 用
        # created_at 做 key 会把两笔当一笔、仓位年龄判断也把新仓当老仓。
        # amend 改单传的是 protected，仍保留首次创建时间（告警计时不重置）。
        _new_open = (info.get("status") != "protected")
        # 2026-12-11：成本损标记必须跨改单保留——频道发过「成本损」信号后，
        # amend_protection 会再次 add() 覆盖 info，若不保留，平仓时
        # 就不知道这笔是成本损、会被误计入连亏（用户明确不算）。
        # 只有真开新仓（_new_open）才清空标记。
        _cost_exit = (False if _new_open
                      else bool(prev.get("cost_exit")) or bool(info.get("cost_exit")))
        self._data[key] = {
            **info,
            "created_at": (info.get("created_at")
                           or (datetime.now().isoformat(timespec="microseconds")
                               if _new_open else prev.get("created_at"))
                           or datetime.now().isoformat(timespec="microseconds")),
            "cost_exit": _cost_exit,
        }
        self._save()

    def remove(self, symbol: str):
        _gone = self._data.pop(symbol.upper(), None)
        if _gone is not None:
            # 2026-12-11：pending 被删 = 仓位管理结束（平仓/判定已平/放弃），
            # 属重大仓位变动，必须 INFO 可见（旧版静默，用户排查 TAG 时
            # 完全看不到记录何时消失）。
            log.info("🗂️ %s pending 已清理（仓位变动）：方向=%s 状态=%s",
                     symbol.upper(), _gone.get("direction", "-"),
                     _gone.get("status", "-"))
            self._save()

    def get(self, symbol: str) -> Optional[Dict[str, Any]]:
        return self._data.get(symbol.upper())

    def mark_cost_exit(self, symbol: str) -> bool:
        """2026-12-14：打「成本损」标记并【立即落盘】。

        旧版在 trader 里直接改内存 dict（pending.get 返回引用），从不 _save：
        进程重启后标记丢失 → 保本平仓被当成亏损计入连亏 → 连亏 3 笔熔断
        误触发（主网会毫无预兆地停止跟单，只能人工 resume）。

        故意不走 add()：add() 里 status != "protected" 会强制把 cost_exit
        清成 False，provisional 仓（兜底阶段就上成本损）标记会被抹掉。
        """
        key = symbol.upper()
        info = self._data.get(key)
        if info is None:
            return False
        info["cost_exit"] = True
        self._save()
        return True

    def all(self) -> Dict[str, Dict[str, Any]]:
        return dict(self._data)

    def on_disk(self, symbol: str) -> bool:
        """从磁盘权威确认这个 symbol 的 pending 是否还在。

        多进程场景：常驻进程内存里有 A，但用户用 CLI 手动 close 平了 A，
        CLI 会删磁盘 pending，常驻进程内存不知道。巡检发现仓位消失时，
        必须先用这个方法确认磁盘上是否还在，否则会对同一笔平仓重复记账
        （CLI 记一次 + 巡检 income 补记一次 → 连亏翻倍、熔断误触发）。
        """
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                disk = json.load(f)
            return symbol.upper() in disk
        except Exception:
            # 读不到磁盘时退回内存状态（不因为读失败就跳过补记）
            return symbol.upper() in self._data

    def sync_from_disk(self):
        """把磁盘状态同步进内存（别的进程改过 state 时调用）"""
        self._load()

    def provisional(self) -> Dict[str, Dict[str, Any]]:
        """还在等真实止盈止损的（只有兜底保护）"""
        return {k: v for k, v in self._data.items()
                if v.get("status", "provisional") == "provisional"}

    def working(self) -> Dict[str, Dict[str, Any]]:
        """限价挂单中、还没成交的（2027-01-01 限价跟单）

        working 不算持仓也不算 provisional：stale() 告警、TP 到达移损、
        主动保本都不应该碰它（单还没成交，保护无从谈起）。
        """
        return {k: v for k, v in self._data.items()
                if v.get("status") == "working"}

    def protected(self) -> Dict[str, Dict[str, Any]]:
        """已挂真实止盈止损、正在跟踪 TP1/TP2 的"""
        return {k: v for k, v in self._data.items()
                if v.get("status") == "protected"}

    def stale(self, minutes: int = 10) -> List[str]:
        out = []
        now = datetime.now()
        for sym, info in self._data.items():
            if info.get("status", "provisional") != "provisional":
                continue
            try:
                t = datetime.fromisoformat(info["created_at"])
                if (now - t).total_seconds() > minutes * 60:
                    out.append(sym)
            except Exception:
                out.append(sym)
        return out


class DryPositionStore:
    """dry-run 下的虚拟持仓，持久化到文件

    否则每次 python main.py 都是新进程，风控永远看到 0 个持仓，
    无法验证「能不能开第二个仓」。
    """

    def __init__(self, path: str):
        self.path = path
        self._data: List[Dict[str, Any]] = []
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    self._data = json.load(f)
            except Exception as e:
                log.warning("读取 dry 持仓失败: %s", e)

    def _save(self):
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)

    def all(self) -> List[Dict[str, Any]]:
        return list(self._data)

    def add(self, pos: Dict[str, Any]):
        self._data = [p for p in self._data if p.get("symbol") != pos.get("symbol")]
        self._data.append(pos)
        self._save()

    def remove(self, symbol: str):
        before = len(self._data)
        self._data = [p for p in self._data if p.get("symbol") != symbol.upper()]
        if len(self._data) != before:
            self._save()

    def clear(self):
        self._data = []
        self._save()


class Executor:
    def __init__(
        self,
        client: BinanceFutures,
        risk: RiskManager,
        dry_run: bool = True,
        notify=None,
        demo_equity: float = 1000.0,
        state_dir: str = "state",
        strict_price_check: bool = True,
        balance_watcher=None,
        mailer=None,
    ):
        self.c = client
        self.risk = risk
        self.dry_run = dry_run
        # 2026-12-05：dry-run 的 pending/虚拟持仓必须和实盘 state 隔离。
        # 以前 --dry-run 直接写 state/pending_protection.json，和实盘共用，
        # 模拟单会被实盘进程读到→误判「仓位已有保护」或重复记账。
        if dry_run and (state_dir or "state").rstrip("/\\") in ("state", ""):
            state_dir = "state_dry"
        self.notify = notify
        self.demo_equity = demo_equity
        # replay 历史消息时关掉价位校验（历史价位与当前价必然不匹配）
        self.strict_price_check = strict_price_check
        self.balance_watcher = balance_watcher
        self.mailer = mailer
        self.pending = PendingStore(os.path.join(state_dir, "pending_protection.json"))
        self.dry = DryPositionStore(os.path.join(state_dir, "dry_positions.json"))
        # 告警邮件限流：同类失败 60 秒最多一封，避免币安抽风时刷爆邮箱
        self._mail_at: Dict[str, float] = {}
        # 2026-12-08：「撤旧保护单未确认」是持续状态，60秒限流不够——
        # 每60秒还会再发一封。用状态集合：同一币只告警一次，直到
        # 下次成功确认撤单/改单才清除。
        self._cancel_unconfirmed_warned: set = set()

    # ------------------------------------------------------------------
    def _alert(self, text: str):
        log.info(text)
        if self.notify:
            try:
                self.notify(text)
            except Exception as e:
                log.warning("告警发送失败: %s", e)

    def _critical(self, text: str, key: str = ""):
        """关键失败（保护单/改单/平仓/撤单）：日志 + TG + 邮件。

        和 _alert 的区别：_alert 只用于「没开成仓、不影响已有仓位」的提示；
        凡是「已经有仓位、但保护或平仓出问题」的，一律走这里发邮件，
        否则机器人在无人值守时裸仓/平不掉都没人知道。

        邮件是异步入队，发送失败只记日志，不影响交易主流程；
        同类告警 60 秒限流，避免一次故障刷几十封。
        """
        log.error("%s", text.replace("\n", " | "))
        if self.notify:
            try:
                self.notify(text)
            except Exception as e:
                log.warning("告警发送失败: %s", e)
        if self.dry_run:
            return          # 模拟盘/回放不发告警邮件，避免测试时刷屏
        if not self.mailer or not getattr(self.mailer, "enabled", False):
            return
        now = time.time()
        k = key or text.splitlines()[0][:40]
        if now - self._mail_at.get(k, 0.0) < 60:
            log.debug("同类告警邮件 60 秒内已发过，跳过: %s", k)
            return
        subject = "【交易机器人告警】" + text.splitlines()[0][:50]
        body = (
            f"时间：{datetime.now():%Y-%m-%d %H:%M:%S}\n"
            f"环境：{'DRY-RUN' if self.dry_run else 'LIVE'}\n\n"
            f"{text}\n\n"
            f"—— 交易机器人自动告警，请尽快检查仓位和挂单"
        )
        try:
            self.mailer.send(subject, body)
            # 2026-11-29：只有成功入队才占限流槽。以前先占位，SMTP 挂掉时
            # 失败那封白占 60 秒，之后真正的重要告警全被跳过。
            self._mail_at[k] = now
        except Exception as e:
            log.error("告警邮件入队失败: %s", e)

    def _notify_open(self, sym, direction, qty, avg, notional, margin,
                     sl, tp, lev, provisional):
        """开仓成功后推一封邮件，手机上能第一时间看到"""
        if not self.mailer:
            return
        tag = "兜底 7%（等真实止盈止损）" if provisional else "完整止盈止损"
        body = (
            f"币种：{sym}\n"
            f"方向：{direction.upper()}\n"
            f"成交价：{avg:.6g}\n"
            f"数量：{qty}\n"
            f"名义价值：{notional:.2f} USDT\n"
            f"保证金：{margin:.2f} USDT（{lev}x）\n"
            f"止损价：{sl:.6g}\n"
            f"止盈价：{tp:.6g}\n"
            f"保护类型：{tag}\n\n"
            f"—— 交易机器人自动通知"
        )
        try:
            self.mailer.send(f"【开仓】{sym} {direction.upper()}", body)
        except Exception as e:
            log.warning("开仓邮件发送失败: %s", e)

    def _notify_closed_by_exchange(self, sym, direction, pnl, entry,
                                   sl, tp, equity,
                                   provisional_sl=None, provisional_tp=None):
        """仓位被交易所止盈/止损单平掉时推邮件。

        这类平仓不走 Executor.close，所以没有平仓邮件；
        用户要求「仓位止盈或止损」时要有邮件通知。
        pnl=None 表示 income 查询失败（盈亏未知），仍要发邮件告知已平仓。
        """
        if not self.mailer:
            return
        # 兜底仓只有 provisional_sl/tp，真实止损止盈为空时用它
        sl = sl or provisional_sl
        tp = tp or provisional_tp
        dir_cn = ("做多(LONG)" if str(direction).upper() == "LONG" else
                  "做空(SHORT)" if str(direction).upper() == "SHORT" else
                  (direction.upper() if direction else "-"))
        if pnl is None:
            kind = "止盈/止损"
            verdict = "本笔盈亏未取到（income 查询失败，请手动核对交易所流水）"
            pct_txt = ""
            pnl_txt = "未取到（请手动核对）"
            subj_pnl = ""
        else:
            kind = "止盈" if pnl > 0 else ("止损" if pnl < 0 else "止盈/止损")
            verdict = f"本笔{('盈利' if pnl > 0 else '亏损' if pnl < 0 else '持平')} {abs(pnl):.2f} USDT"
            pct = (pnl / (equity - pnl) * 100) if (equity - pnl) > 0 else None
            pct_txt = (f"（占平仓前权益 {pct:+.2f}%）" if pct is not None else "")
            pnl_txt = f"{pnl:+.2f} USDT（已含手续费/资金费）"
            subj_pnl = f" {pnl:+.2f}U"
        body = (
            f"结论：{verdict}{pct_txt}\n"
            f"币种：{sym}\n"
            f"方向：{dir_cn}\n"
            f"平仓方式：交易所{kind}条件单自动触发（非机器人手动平仓）\n"
            f"开仓价：{entry if entry else '-'}\n"
            f"止损价：{sl if sl else '-'}\n"
            f"止盈价：{tp if tp else '-'}\n"
            f"净盈亏：{pnl_txt}\n"
            f"当前账户权益：{equity:.2f} USDT\n\n"
            f"—— 交易机器人自动通知"
        )
        try:
            self.mailer.send(f"【{kind}平仓】{sym}{subj_pnl}", body)
        except Exception as e:
            log.warning("止盈/止损平仓邮件发送失败: %s", e)

    # 平仓原因中文对照：reason 是内部英文/缩写，邮件里翻成人话（未知原样显示）
    _CLOSE_REASON_CN = {
        "manual": "手动平仓",
        "AME": "改单后止损挂不上，紧急平仓防裸仓",
        "EM": "保护单异常，紧急平仓",
        "slip": "成交滑点超限，紧急平仓",
        "SLIP": "成交滑点超限，紧急平仓",
        "close": "按频道离场信号平仓",
        "CLOSE": "按频道离场信号平仓",
        "stop": "触发停用开关，平仓",
        "cost_exit": "成本损保本离场",
    }

    def _notify_close(self, sym, side, pnl, reason, equity, entry=None, fill_px=None):
        """平仓后推邮件：明确结论、方向、价格、原因、权益（2026-12-24 细化）。"""
        if not self.mailer:
            return
        verdict = ("盈利" if pnl > 0 else "亏损" if pnl < 0 else "持平")
        reason_cn = self._CLOSE_REASON_CN.get(str(reason), str(reason))
        dir_cn = "做多(LONG)" if str(side).upper() == "LONG" else (
            "做空(SHORT)" if str(side).upper() == "SHORT" else str(side))
        pct = (pnl / (equity - pnl) * 100) if (equity - pnl) > 0 else None
        pct_txt = (f"（占平仓前权益 {pct:+.2f}%）" if pct is not None else "")
        price_lines = ""
        if entry is not None:
            price_lines += f"开仓价：{entry:.6g}\n"
        if fill_px is not None:
            price_lines += f"平仓价：{fill_px:.6g}\n"
        body = (
            f"结论：本笔{verdict} {abs(pnl):.2f} USDT{pct_txt}\n"
            f"币种：{sym}\n"
            f"方向：{dir_cn}\n"
            f"{price_lines}"
            f"净盈亏：{pnl:+.2f} USDT（已含手续费/资金费）\n"
            f"平仓原因：{reason_cn}\n"
            f"当前账户权益：{equity:.2f} USDT\n\n"
            f"—— 交易机器人自动通知"
        )
        try:
            self.mailer.send(f"【{verdict}平仓】{sym} {pnl:+.2f}U｜{reason_cn}", body)
        except Exception as e:
            log.warning("平仓邮件发送失败: %s", e)

    def _check_balance(self, context: str = "", equity: float = None):
        """交易后检查余额，跨档发邮件。失败不影响主流程。
        2026-12-08：可传已知 equity，避免重复查余额（省 5 权重）。"""
        if self.dry_run or not self.balance_watcher:
            return
        try:
            if equity is None:
                equity = self.c.get_balance()["total"]
            self.balance_watcher.check(equity, context)
        except Exception as e:
            log.warning("余额检查失败: %s", e)

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    def _funding_adverse(self, sym: str, direction: str) -> str:
        """资金费率方向过滤（2026-12-31 从 open() 抽出，便于回归覆盖）。

        返回拒绝原因字符串；空字符串 = 放行。
        口径（币安 U 本位）：正费率=多头付空头 → 正费率超阈值禁开多；
        负费率=空头付多头 → 负费率超阈值禁开空。只拦要付资金费的那一侧。
        阈值 max_funding_rate_pct（%/8h）；0 关闭；strict_price_check=False
        （回放）不查；读取失败一律放行（它只是补充过滤，不能因它丢单）。
        """
        _max_fund = float(getattr(self, "max_funding_rate_pct", 0.1) or 0)
        if _max_fund <= 0 or not self.strict_price_check:
            return ""
        try:
            _fr = self.c.get_funding_rate(sym)  # 小数，如 -0.00257；None=读取失败
        except Exception as e:
            log.warning("%s 资金费率读取失败(%s)，跳过该过滤", sym, e)
            return ""
        if _fr is None:
            log.warning("%s 资金费率读取失败（接口无数据），跳过该过滤（不拒单）", sym)
            return ""
        _fr_pct = _fr * 100
        if abs(_fr_pct) <= _max_fund:
            return ""
        _adverse = ((_fr > 0 and direction == "long")
                    or (_fr < 0 and direction == "short"))
        if not _adverse:
            log.info("%s 资金费率 %.4f%% 对本方向有利（可收资金费），放行",
                     sym, _fr_pct)
            return ""
        log.warning("🚫 %s 资金费率 %.4f%%/轮（%s）> %.3f%%，拒绝%s"
                    "（开这一侧每轮要付资金费）",
                    sym, _fr_pct,
                    "正费率多头付" if _fr > 0 else "负费率空头付",
                    _max_fund, "开多" if direction == "long" else "开空")
        return (f"资金费率 {_fr_pct:.4f}% 对本方向不利（需付资金费），拒绝开仓")

    # ------------------------------------------------------------------
    # 挂单（限价）跟单（2027-01-01，用户确认）
    # ------------------------------------------------------------------
    def place_limit(self, sig: Signal, equity: float) -> OrderResult:
        """挂单计划 → 挂 LIMIT GTC 单等成交。

        与市价 open() 的区别：不立即建仓，先挂限价单；
        成交后的保护单在 activate_working() 里挂。dry-run 不发真实订单，
        写 working 记录由 housekeeping 按标记价模拟成交。
        """
        sym = sig.symbol
        direction = sig.direction
        limit_price = float(sig.entry or 0)
        if limit_price <= 0 or direction not in ("long", "short"):
            return OrderResult(False, sym, direction, error="挂单价/方向缺失")
        notional, margin = self._calc_size(equity, sig)
        qty = notional / limit_price        # 限价单按挂单价折算数量
        side = "BUY" if direction == "long" else "SELL"
        # 挂单价已在成交侧（多单挂价 > 现价 / 空单挂价 < 现价）→ 交易所会
        # 立即按 taker 成交，等效市价追单。限价的意义就是等回调，拒绝。
        try:
            mark = self.c.get_mark_price(sym)
        except Exception:
            mark = 0.0
        if mark > 0:
            # 挂单价已被现价穿越的两种可能：
            # a) 行情已回调到位 → 限价单会立即按更优现价成交（比挂价还好）→ 放行
            # b) 已穿越止损位 → 计划失效 → 拒绝
            # 无止损参考的挂单：穿越超 3% 按计划失效处理，小额穿越放行
            _sl = sig.sl
            if direction == "long" and limit_price > mark:
                if _sl is not None and mark <= _sl:
                    return OrderResult(
                        False, sym, direction,
                        error=f"现价 {mark:.6g} 已跌破止损 {_sl:.6g}，挂单计划失效，拒绝")
                if _sl is None and limit_price > mark * 1.03:
                    return OrderResult(
                        False, sym, direction,
                        error=f"现价 {mark:.6g} 已远低于挂单价（>3%）且无止损参考，拒绝")
                log.info("%s 现价 %.6g 已到挂单区（挂价 %.6g），限价单将按更优现价立即成交",
                         sym, mark, limit_price)
            if direction == "short" and limit_price < mark:
                if _sl is not None and mark >= _sl:
                    return OrderResult(
                        False, sym, direction,
                        error=f"现价 {mark:.6g} 已涨破止损 {_sl:.6g}，挂单计划失效，拒绝")
                if _sl is None and limit_price < mark * 0.97:
                    return OrderResult(
                        False, sym, direction,
                        error=f"现价 {mark:.6g} 已远高于挂单价（>3%）且无止损参考，拒绝")
                log.info("%s 现价 %.6g 已到挂单区（挂价 %.6g），限价单将按更优现价立即成交",
                         sym, mark, limit_price)
        # 风控：working 挂单不占常规槽位（成交后是 light 仓，与市价常规仓
        # 正交），这里只按真实持仓做限额检查
        try:
            positions = list(self.c.get_positions() or [])
        except Exception:
            positions = []
        self.risk.check_open(
            symbol=sym, notional=qty * limit_price, margin=margin,
            equity=equity, leverage=max(1, sig.leverage),
            open_positions=positions)
        coid = _coid_info("LM", sym, direction,
                          f"{limit_price}|{sig.sl}|{sig.tp1}|{sig.signal_id}")
        info = {
            "status": "working", "order_type": "LIMIT",
            "limit_price": limit_price,
            "entry_low": sig.entry_low, "entry_high": sig.entry_high,
            "direction": direction, "qty": qty, "leverage": sig.leverage,
            "sl": sig.sl, "tp": sig.tp1,
            "tp_all": list(sig.tp_all or []),
            "light": bool(sig.light),
            # 兜底百分比随单落盘：activate_working 里没有 Signal，从记录读
            "prov_sl_pct": sig.provisional_sl_pct,
            "prov_tp_pct": sig.provisional_tp_pct,
            "raw": (getattr(sig, "raw", "") or "")[:80],
        }
        if self.dry_run:
            info["dry_run"] = True
            self.pending.add(sym, info)
            self._alert(
                f"📌 [DRY-RUN] {sym} {direction.upper()} 限价挂单\n"
                f"   挂单价 {limit_price:.6g}"
                + (f"（区间 {sig.entry_low}-{sig.entry_high}）"
                   if sig.entry_low else "")
                + f"\n   SL {sig.sl if sig.sl is not None else '成交后兜底5%'}"
                f" | TP 末档 {sig.tp1 if sig.tp1 is not None else '成交后兜底7%'}\n"
                f"   {margin:.2f}U × {sig.leverage}x = {notional:.1f}U 名义\n"
                f"   成交由巡检按标记价模拟，超时自动撤销")
            return OrderResult(True, sym, direction, qty, limit_price,
                               notional, margin, dry_run=True)
        # live：先清该币历史挂单（幽灵单），再挂限价
        try:
            self.c.cancel_all(sym)
            left = self.c.get_open_orders(sym, strict=True)
            if left:
                raise BinanceError(-1, f"仍有 {len(left)} 个挂单未撤掉")
        except Exception as e:
            log.error("%s 挂限价单前清理历史挂单失败: %s", sym, e)
            self._alert(f"⚠️ {sym} 挂单前无法清理历史挂单，已放弃\n"
                        f"   原因：{e}")
            return OrderResult(False, sym, direction,
                               error=f"挂单前清理历史挂单失败: {e}")
        try:
            self.c.set_margin_type(sym, isolated=True)
        except BinanceError as e:
            if e.code not in (-4048, -4047):
                raise
        self.c.set_leverage(sym, max(1, sig.leverage))
        order = self.c.limit_order(sym, side, qty, limit_price, coid)
        info["order_id"] = str(order.get("orderId", ""))
        info["coid"] = coid
        self.pending.add(sym, info)
        self._alert(
            f"📌 {sym} {direction.upper()} 限价挂单已挂\n"
            f"   挂单价 {limit_price:.6g}"
            + (f"（区间 {sig.entry_low}-{sig.entry_high}）"
               if sig.entry_low else "")
            + f"\n   SL {sig.sl if sig.sl is not None else '成交后兜底5%'}"
            f" | TP 末档 {sig.tp1 if sig.tp1 is not None else '成交后兜底7%'}\n"
            f"   {margin:.2f}U × {sig.leverage}x = {notional:.1f}U 名义\n"
            f"   成交后自动挂保护；超时自动撤销")
        return OrderResult(True, sym, direction, qty, limit_price,
                           notional, margin)

    def check_fill(self, sym: str, info: Dict[str, Any]) -> str:
        """working 挂单成交检测：'filled' / 'gone' / ''（未成交继续等）"""
        if self.dry_run or info.get("dry_run"):
            try:
                mark = self.c.get_mark_price(sym)
            except Exception:
                return ""
            lp = _num(info.get("limit_price"))
            if mark <= 0 or lp <= 0:
                return ""
            d = info.get("direction")
            if d == "long" and mark <= lp:
                return "filled"
            if d == "short" and mark >= lp:
                return "filled"
            return ""
        # live：持仓出现该币 → 成交
        try:
            poss = self.c.get_positions() or []
        except Exception:
            return ""
        for p in poss:
            if (p.get("symbol") or "").upper() == sym.upper():
                if abs(_num(p.get("positionAmt"))) > 0:
                    return "filled"
        # 无持仓 → 订单还在挂吗？不在了 = 被撤（手动/交易所），需清记录
        try:
            oos = self.c.get_open_orders(sym, strict=True)
        except Exception:
            return ""
        coid = info.get("coid") or ""
        for o in oos:
            if coid and (o.get("clientOrderId") == coid
                         or str(o.get("orderId")) == str(info.get("order_id"))):
                return ""
        return "gone"

    def activate_working(self, sym: str) -> bool:
        """working 挂单已成交 → 挂保护单 → pending 转 protected/provisional"""
        info = self.pending.get(sym) or {}
        if info.get("status") != "working":
            return False
        direction = info.get("direction") or ""
        if direction not in ("long", "short"):
            return False
        side = "BUY" if direction == "long" else "SELL"
        pos_side = "LONG" if direction == "long" else "SHORT"
        live = not (self.dry_run or info.get("dry_run"))
        if live:
            poss = self.c.get_positions() or []
            pos = next((p for p in poss
                        if (p.get("symbol") or "").upper() == sym.upper()
                        and abs(_num(p.get("positionAmt"))) > 0), None)
            if not pos:
                log.warning("%s 挂单成交检测误报（无持仓），保持 working", sym)
                return False
            # LIMIT GTC 可能部分成交、剩余仍挂着：撤掉剩余，以实际持仓为准
            try:
                self.c.cancel_all(sym)
            except Exception:
                pass
            entry = _num(pos.get("entryPrice")) or _num(info.get("limit_price"))
            qty = abs(_num(pos.get("positionAmt")))
        else:
            entry = _num(info.get("limit_price"))
            qty = _num(info.get("qty"))
        if entry <= 0 or qty <= 0:
            log.error("%s 挂单成交但 entry/qty 异常（%s/%s）", sym, entry, qty)
            return False
        leverage = max(1, int(info.get("leverage") or 3))
        # 保护价：信号带真实止损用真实的，缺省兜底 5%；止盈取末档，缺省兜底 7%
        sl_real = info.get("sl")
        tp_all = [float(x) for x in (info.get("tp_all") or []) if x]
        slp = _num(info.get("prov_sl_pct")) or 5.0
        tpp = _num(info.get("prov_tp_pct")) or 7.0
        sl_price = (float(sl_real) if sl_real is not None else
                    (entry * (1 + slp / 100) if direction == "short"
                     else entry * (1 - slp / 100)))
        tp_price = (tp_all[-1] if tp_all else
                    (entry * (1 - tpp / 100) if direction == "short"
                     else entry * (1 + tpp / 100)))
        sl_price = self._clamp_sl_loss_side(sl_price, direction, entry, sym)
        # 止损必须在实际成本的不利侧，否则挂上就平
        if direction == "long" and not sl_price < entry:
            self._critical(
                f"⚠️ {sym} 限价单成交 @{entry:.6g}，但止损 {sl_price:.6g} 不在"
                f"成本下方（信号止损疑似有误），未挂保护\n"
                f"   请立即人工处理该仓位！",
                key=f"limit_sl_side_{sym}")
            return False
        if direction == "short" and not sl_price > entry:
            self._critical(
                f"⚠️ {sym} 限价单成交 @{entry:.6g}，但止损 {sl_price:.6g} 不在"
                f"成本上方（信号止损疑似有误），未挂保护\n"
                f"   请立即人工处理该仓位！",
                key=f"limit_sl_side_{sym}")
            return False
        coid_sl = _coid_info("WSL", sym, direction, f"{entry}|{sl_price}")
        coid_tp = _coid_info("WTP", sym, direction, f"{entry}|{tp_price}")
        status_final = "protected" if sl_real is not None else "provisional"
        if live:
            # 一侧校验同 open()：价格已穿越的保护单挂上就触发
            mark = self.c.get_mark_price(sym)
            sl_ok = sl_price > mark if direction == "short" else sl_price < mark
            tp_ok = tp_price < mark if direction == "short" else tp_price > mark
            if not sl_ok:
                self._critical(
                    f"⚠️ {sym} 限价单成交 @{entry:.6g}，但止损价 {sl_price:.6g} "
                    f"已在当前价 {mark:.6g} 错误一侧，跳过挂单\n"
                    f"   价格已穿越止损位，请立即人工确认！",
                    key=f"limit_sl_crossed_{sym}")
                return False
            r = self.c.stop_loss(sym, pos_side, sl_price, coid_sl)
            sl_id = str(r.get("orderId", ""))
            if not sl_id:
                raise BinanceError(-1, "止损单未能挂上，拒绝留裸仓")
            tp_id = ""
            if tp_ok:
                try:
                    rr = self.c.take_profit(sym, pos_side, tp_price, coid_tp)
                    tp_id = str(rr.get("orderId", ""))
                except Exception as e:
                    log.error("%s 止盈挂单失败（止损已生效）: %s", sym, e)
        else:
            self.dry.add({
                "symbol": sym,
                "amount": qty if direction == "long" else -qty,
                "side": pos_side, "entry": entry, "mark": entry,
                "leverage": leverage,
            })
        self.pending.add(sym, {
            "status": status_final,
            "direction": direction, "entry": entry, "qty": qty,
            "sl": sl_price, "tp": tp_price,
            "tp_all": tp_all or [tp_price],
            "leverage": leverage, "light": bool(info.get("light")),
            "limit_filled_at": datetime.now().isoformat(
                timespec="microseconds"),
            **({"dry_run": True} if not live else {}),
        })
        self._alert(
            f"✅ {sym} 限价挂单成交 @ {entry:.6g}（{direction.upper()}）\n"
            f"   已挂 SL {sl_price:.6g} | TP {tp_price:.6g}"
            f"{'（末档）' if tp_all else '（兜底7%）'}\n"
            f"   数量 {qty:.6g}，{'真实止损' if sl_real is not None else '兜底止损5%'}")
        return True

    def cancel_working(self, sym: str, reason: str = "") -> bool:
        """撤 working 挂单（超时 / 频道平仓信号 / 更新计划）"""
        info = self.pending.get(sym) or {}
        if info.get("status") != "working":
            return False
        if not (self.dry_run or info.get("dry_run")):
            try:
                self.c.cancel_all(sym)
                left = self.c.get_open_orders(sym, strict=True)
                if left:
                    log.error("%s 撤限价单后仍有 %d 个挂单", sym, len(left))
                    return False
            except Exception as e:
                log.error("%s 撤限价单失败: %s", sym, e)
                self._critical(f"⚠️ {sym} 限价挂单撤销失败：{e}\n"
                               f"   请手动撤销，防止意外成交",
                               key=f"limit_cancel_{sym}")
                return False
        self.pending.remove(sym)
        self._alert(f"🗑 {sym} 限价挂单已撤销"
                    + (f"（{reason}）" if reason else ""))
        return True

    def _clamp_sl_loss_side(self, sl_price, direction: str, entry: float, sym: str):
        """亏损侧止损超过 max_sl_pct 时收窄到该百分比；盈利侧移损不碰。

        统一给开仓首挂、改单、补读旧单三处调用，避免任何一条路径绕过 7% 上限。
        """
        if not sl_price or not entry or entry <= 0:
            return sl_price
        _max_sl = float(getattr(self, "max_sl_pct", 7.0) or 0)
        if _max_sl <= 0:
            return sl_price
        _sl = float(sl_price)
        _dist = abs(_sl - entry) / entry * 100
        _loss_side = ((direction == "long" and _sl < entry)
                      or (direction == "short" and _sl > entry))
        if _loss_side and _dist > _max_sl:
            _new = (entry * (1 - _max_sl / 100) if direction == "long"
                    else entry * (1 + _max_sl / 100))
            log.info("✂️ %s 止损收窄：%.6g 距成交价 %.2f%% > %.1f%% → %.6g（%.1f%%）",
                     sym, _sl, _dist, _max_sl, _new, _max_sl)
            return _new
        return _sl

    def _calc_size(self, equity: float, sig: Signal) -> tuple:
        """返回 (notional, margin)。margin_pct 优先于 position_pct"""
        lev = max(1, sig.leverage)
        if sig.margin_pct is not None:
            margin = equity * sig.margin_pct
            return margin * lev, margin
        notional = equity * sig.position_pct
        return notional, notional / lev

    # ------------------------------------------------------------------
    def open(self, sig: Signal) -> OrderResult:
        sym = sig.symbol.upper()
        direction = sig.direction.lower()
        side = "BUY" if direction == "long" else "SELL"
        pos_side = "LONG" if direction == "long" else "SHORT"
        provisional = not sig.has_real_protection

        try:
            # ---------- 0. 币种存在性 ----------
            # 必须在最前面拦：拼错的币种（BTCUSDCUSDT / 不存在的山寨）
            # 如果不提前拒绝，会走到后面用 fallback 价格继续算，容易出怪问题
            try:
                self.c.get_filters(sym)
            except BinanceError as e:
                return OrderResult(False, sym, direction,
                                   error=f"{sym} 不在币安 USDT 本位合约市场: {e}")

            # ---------- 1. 权益 / 仓位 ----------
            try:
                bal = self.c.get_balance()
                equity = bal["total"]
                positions = self.c.get_positions()
            except BinanceError:
                if not self.dry_run:
                    raise
                equity = self.demo_equity
                positions = []
                log.warning("dry-run 无法查询账户，使用虚拟权益 %.2fU", equity)

            # dry-run 时把之前虚拟开的仓也算进风控，才能验证多仓限制
            if self.dry_run:
                positions = positions + self.dry.all()

            # 2026-12-18：轻仓单用 10% 保证金，且不占 max_open_positions 的
            # 2 个槽位。按 pending 里的 light 标记给现有持仓打标，
            # 风控据此把轻仓排除在「持仓数」之外（保证金仍按真实占用算）。
            positions = [dict(p_) for p_ in positions]
            _light_syms = {
                str(s).upper() for s, info in (self.pending.all() or {}).items()
                if info.get("light")
            }
            for p_ in positions:
                p_["_light"] = str(p_.get("symbol") or "").upper() in _light_syms

            self.risk.set_start_equity(equity)

            # 数量必须用「当前市价」算，不能用信号里的历史入场价：
            # 信号从发出到执行可能隔几分钟，价格早变了，用历史价算会导致实际名义偏离预算
            try:
                # force=True：跳过 3 秒缓存。滑点校验必须用此刻的价格，
                # 旧缓存可能刚好在插针前，拿它算 1% 会放过真实追高。
                mark = self.c.get_mark_price(sym, force=True)
            except Exception as e:
                if not self.strict_price_check and sig.entry:
                    mark = sig.entry
                    log.warning("取市价失败(%s)，退回用信号入场价 %s 估算（回放）", e, mark)
                else:
                    # 实盘拿不到实时价就别下单——没有价格基准，滑点校验形同虚设
                    return OrderResult(False, sym, direction,
                                       error=f"无法获取 {sym} 实时市价，拒绝开仓（无法校验滑点）: {e}")

            # 2026-12-18（用户口径）：滑点保护——当前价偏离信号入场价超过
            # max_slip_pct%（默认1%）就拒绝下单。频道信号到执行有延迟，
            # 追高开仓会让止损相对成交价变得极宽（BLESS 滑点3.91%亏16U）。
            # 只对带入场价的信号生效；回放(strict_price_check=False)跳过。
            _max_slip = float(getattr(self, "max_slip_pct", 1.0) or 0)
            if (_max_slip > 0 and self.strict_price_check and sig.entry
                    and mark > 0):
                _slip = abs(mark - sig.entry) / sig.entry * 100
                if _slip > _max_slip:
                    log.warning("🚫 %s 滑点过大：信号价 %.6g → 当前价 %.6g "
                                "偏离 %.2f%% > %.1f%%，拒绝开仓（防追高）",
                                sym, sig.entry, mark, _slip, _max_slip)
                    return OrderResult(False, sym, direction,
                                       error=f"滑点 {_slip:.2f}% > {_max_slip:.1f}% 上限，"
                                             f"信号价 {sig.entry:.6g} 当前价 {mark:.6g}，拒绝开仓")

            # 2026-12-21（用户口径）：资金费率方向过滤——防多空拥挤被资金费蚕食。
            # 2026-12-31 修正方向：币安 U 本位口径是【正费率多头付空头、负费率空头付多头】，
            # 所以会被资金费蚕食的是「正费率开多、负费率开空」；旧版写成
            # 「负费率禁开多、正费率禁开空」，拦的恰好是能收资金费的方向，与
            # config 注释（防被资金费蚕食/挤兑）相反。
            # 逻辑抽到 _funding_adverse() 里，便于回归直接覆盖。
            _fr_err = self._funding_adverse(sym, direction)
            if _fr_err:
                return OrderResult(False, sym, direction, error=_fr_err)

            ref_price = sig.entry or mark        # 仅用于日志和信号合理性校验
            notional, margin = self._calc_size(equity, sig)

            # 已有持仓锁定的保证金要从可用额度里扣：
            # 否则第一仓亏一点，权益缩水但第一仓保证金已锁定，
            # 第二仓按新权益算 50% → 合计超过 100% → 永远开不了第二仓
            used_margin = 0.0
            for p_ in positions:
                lv = max(1, int(p_.get("leverage", 1)))
                used_margin += abs(p_["amount"] * p_["mark"]) / lv

            # 可用保证金：优先用币安返回的真实 availableBalance，而不是
            # equity - 估算占用。原因：
            #  1) 全仓仓位、挂单冻结、未实现盈亏都会影响真实可用额度，估算必然有偏差；
            #  2) 实测估算 1325.41U vs 真实 1324.83U，按估算下调后仍超 0.58U，
            #     币安直接 -2019 Margin is insufficient 拒单，主网同样会踩。
            # 留 1% 安全垫，避免四舍五入/手续费/未实现盈亏波动导致刚好超限。
            # dry-run 时虚拟仓位不在币安真实余额里，仍用「权益-估算占用」才能验证多仓限制
            real_avail = bal.get("available") if not self.dry_run else None
            avail = float(real_avail) if real_avail is not None else (equity - used_margin)
            avail = max(0.0, avail * 0.99)
            if avail <= 0:
                return OrderResult(False, sym, direction,
                                   error=f"可用保证金不足（权益 {equity:.2f}U，"
                                         f"可用 {avail:.2f}U，已占用估算 {used_margin:.2f}U）")
            if margin > avail:
                # 可用额度不到目标一半时直接拒绝：
                # 硬开出来的仓位会远小于预期，还可能低于最小下单量
                target_pct = sig.margin_pct if sig.margin_pct is not None else sig.position_pct
                if avail < equity * target_pct * 0.5:
                    return OrderResult(False, sym, direction,
                                       error=f"可用保证金不足（权益 {equity:.2f}U，"
                                             f"已占用 {used_margin:.2f}U，可用 {avail:.2f}U，"
                                             f"目标 {margin:.2f}U）")
                log.info("%s 保证金按可用额度下调 %.2fU → %.2fU（权益 %.2fU，"
                         "币安可用 %.2fU，已占用估算 %.2fU，含1%%安全垫）",
                         sym, margin, avail, equity,
                         float(bal.get("available") or 0), used_margin)
                margin = avail
                notional = margin * max(1, sig.leverage)
                # 2026-12-05：同步下调后的 available 给风控。旧版传原始
                # real_avail，风控反推 used_margin=equity-real_avail，再加
                # 下调后的 margin = 100%，必然超 98% → 第二仓恒被拒。
                # 用开仓前的口径：available_after = equity - margin。
                real_avail = equity - margin

            # 2026-12-07：用 Decimal 做除法。float 除法会有 1ulp 误差，
            # 如 119.1/39.7 = 2.9999999999999996 → 向下取整成 2 档，
            # 名义只有目标的 67%（-33%），甚至跌破 minNotional 被拒。
            from decimal import Decimal as _D
            try:
                _q = float(_D(str(notional)) / _D(str(mark)))
            except Exception:
                _q = notional / mark
            qty = self.c.round_qty(sym, _q)
            est_notional = qty * mark            # 风控用这个，与实际成交口径一致

            # 数量为 0 要在风控前拦掉，否则风控会报「名义价值 0 低于最小」，
            # 提示不准确（真实原因是数量取整后低于该交易对最小下单量）
            if qty <= 0:
                return OrderResult(False, sym, direction,
                                   error=f"下单数量取整后为 0（预算名义 {notional:.2f}U，"
                                         f"价格 {mark:.6g}，低于该交易对最小下单量）")

            # 名义价值低于该交易对 minNotional → 币安 -1013 拒单。
            # exchangeInfo 里已解析出 minNotional（部分币是 20/100U，不是默认 5U），
            # 这里提前拦掉并说明阈值，避免用户只看到「下单失败」摸不着头脑。
            try:
                min_notional = float(self.c.get_filters(sym).get("minNotional") or 0)
            except Exception:
                min_notional = 0.0
            if min_notional > 0 and est_notional < min_notional:
                return OrderResult(
                    False, sym, direction,
                    error=f"{sym} 名义 {est_notional:.2f}U 低于币安最小 "
                          f"{min_notional:.2f}U（数量 {qty}，价格 {mark:.6g}），"
                          f"需加大保证金或换币种")

            # 取整会让实际名义偏离目标：高价币（BTC）stepSize 粗，偏差可能很大。
            # 权益越小偏差越大，必须提示，否则以为开了 150% 实际只有 80%
            if notional > 0 and est_notional < notional * 0.85:
                log.warning(
                    "%s 数量取整后名义 %.1fU，比目标 %.1fU 少 %.0f%%"
                    "（价格 %.6g，数量 %s）。权益越小偏差越大",
                    sym, est_notional, notional,
                    (1 - est_notional / notional) * 100, mark, qty)
                self._alert(
                    f"⚠️ {sym} 实际仓位偏小\n"
                    f"   目标名义 {notional:.1f}U → 实际 {est_notional:.1f}U"
                    f"（-{(1-est_notional/notional)*100:.0f}%）\n"
                    f"   原因：价格 {mark:.6g}，最小数量单位限制")

            # ---------- 2. 风控 ----------
            self.risk.check_open(
                symbol=sym,
                notional=est_notional,
                margin=margin,
                equity=equity,
                leverage=sig.leverage,
                open_positions=positions,
                available=real_avail,
            )

            # ---------- 3. 真实值方向 + 距离校验 ----------
            if sig.has_real_protection and sig.entry:
                if direction == "long" and not (sig.sl < sig.entry < sig.tp1):
                    return OrderResult(False, sym, direction,
                                       error=f"多单价位不合理 entry={sig.entry} sl={sig.sl} tp={sig.tp1}")
                if direction == "short" and not (sig.tp1 < sig.entry < sig.sl):
                    return OrderResult(False, sym, direction,
                                       error=f"空单价位不合理 entry={sig.entry} sl={sig.sl} tp={sig.tp1}")

            # 距离校验：信号里自带的价位也要检查是否离谱。
            # 频道笔误（止损多打一个 0）会挂出「永远不触发」的止损 = 裸奔
            # 回放时 strict_price_check=False（历史价位与当前价必然不匹配），跳过
            if not provisional and mark > 0 and self.strict_price_check:
                for label, price, hi in (("止损", sig.sl, 0.25), ("止盈", sig.tp1, 0.60)):
                    if price is None:
                        continue
                    dist = abs(price - mark) / mark
                    if dist <= 0.005:
                        return OrderResult(
                            False, sym, direction,
                            error=f"{label}价 {price:.6g} 距当前价 {mark:.6g} 仅 {dist*100:.2f}%，"
                                  f"太近会被立即触发，拒绝开仓")
                    if dist > hi:
                        return OrderResult(
                            False, sym, direction,
                            error=f"{label}价 {price:.6g} 距当前价 {mark:.6g} 为 {dist*100:.1f}%，"
                                  f"超过 {hi*100:.0f}% 上限，疑似写错，拒绝开仓")

            # ---------- 4. 计算保护价位 ----------
            slp = sig.provisional_sl_pct / 100
            tpp = sig.provisional_tp_pct / 100

            def calc_prov(base: float):
                """兜底价位基于实际成交价算；频道自带的止盈（末档 tp2）优先保留。

                2026-11-23：以前只有 tp+sl 都齐（has_real_protection）才用频道止盈，
                否则一律兜底 7% —— 导致「开仓自带止盈但缺止损」时 tp2 没挂上，
                频道喊到末档时交易所挂的还是兜底价。现在 tp 与 sl 独立处理：
                有频道止盈就用它（挂末档），只有缺失的那一边才用兜底。
                """
                s = base * (1 + slp) if direction == "short" else base * (1 - slp)
                t = base * (1 - tpp) if direction == "short" else base * (1 + tpp)
                # 频道自带止盈优先（无论 sl 是否齐全），避免 tp2 被兜底 7% 覆盖
                if sig.tp1 is not None:
                    t = sig.tp1
                # 只有 tp+sl 都齐才用频道止损（方向校验要求两者都在）
                if not provisional:
                    return sig.sl, t
                return s, t

            prov_sl, prov_tp = calc_prov(mark)   # dry-run 展示用，实盘会在成交后重算

            coid_open = _coid("OP", sig)
            coid_sl = _coid("PS" if provisional else "SL", sig)
            coid_tp = _coid("PT" if provisional else "TP", sig)

            # ---------- 5. dry_run ----------
            if self.dry_run:
                tag = "兜底" if provisional else "完整"
                self._alert(
                    f"[DRY-RUN][{tag}] {sym} {direction.upper()} {qty} @~{ref_price:.6g} "
                    f"名义 {qty*ref_price:.2f}U 保证金 {margin:.2f}U ({sig.leverage}x)\n"
                    f"   SL {prov_sl:.6g} | TP {prov_tp:.6g} | coid={coid_open}"
                )
                # 2026-12-31：dry-run 也必须写完整的 pending（status/created_at），
                # 否则 _handle_profit_move / _be_retry / _probe_auto_breakeven 三处
                # 判定拿不到 status → 直接跳过，用 dry-run 观察测试网时兜底仓
                # 永远不移损/不保本，且回放路径验证不到真实逻辑。
                if provisional:
                    self.pending.add(sym, {
                        "created_at": datetime.now().isoformat(timespec="microseconds"),
                        "status": "provisional",
                        "direction": direction, "entry": ref_price, "qty": qty,
                        "provisional_sl": prov_sl, "provisional_tp": prov_tp,
                        "leverage": sig.leverage, "dry_run": True,
                        "light": bool(sig.light),
                    })
                else:
                    self.pending.add(sym, {
                        "created_at": datetime.now().isoformat(timespec="microseconds"),
                        "status": "protected",
                        "direction": direction, "entry": ref_price, "qty": qty,
                        "tp": prov_tp, "sl": prov_sl,
                        "tp_all": list(sig.tp_all or ([prov_tp] if prov_tp else [])),
                        "leverage": sig.leverage, "dry_run": True,
                        "light": bool(sig.light),
                    })
                # 记录虚拟持仓，后续 dry-run 的风控才能看到它
                self.dry.add({
                    "symbol": sym,
                    "amount": qty if direction == "long" else -qty,
                    "side": pos_side,
                    "entry": ref_price,
                    "mark": ref_price,
                    "leverage": sig.leverage,
                })
                return OrderResult(True, sym, direction, qty, ref_price,
                                   qty * ref_price, margin, dry_run=True,
                                   provisional=provisional)

            # ---------- 6. 下单 ----------
            # 开仓前必须清掉该币的历史挂单：
            # 上一次仓位被止损平掉后，旧的止盈单（closePosition=true）会留在交易所，
            # 新仓位一开，它一触发就把新仓平掉 —— 这种「幽灵单」极难排查。
            # 清不掉就不开仓（宁可不下单，也不下可能被误平的单）
            try:
                self.c.cancel_all(sym)
                # cancel_all 内部会把单次撤单失败吞成 warning，必须复核真的清空了：
                # 残留的 closePosition 条件单会在新仓开出的瞬间把它平掉
                left = self.c.get_open_orders(sym, strict=True)
                if left:
                    raise BinanceError(-1, f"仍有 {len(left)} 个挂单未撤掉")
            except Exception as e:
                log.error("%s 开仓前清理历史挂单失败，拒绝开仓: %s", sym, e)
                self._alert(f"⚠️ {sym} 开仓前无法清理历史挂单，已放弃开仓\n"
                            f"   原因：{e}\n"
                            f"   请手动检查该币是否有残留条件单")
                return OrderResult(False, sym, direction,
                                   error=f"开仓前无法清理历史挂单: {e}")

            # 逐仓：每个仓位独立保证金，单仓爆仓最多亏掉该仓保证金，不牵连其他仓位
            try:
                self.c.set_margin_type(sym, isolated=True)
            except BinanceError as e:
                # -4048 有持仓 / -4047 有挂单 时币安不允许改保证金模式
                if e.code in (-4048, -4047):
                    log.error("%s 无法切换逐仓（%s）", sym, e)
                    self._alert(
                        f"⚠️ {sym} 已有持仓/挂单，无法切换成逐仓，已放弃开仓\n"
                        f"   原因：{e}\n"
                        f"   处理：先平掉该币仓位或撤掉挂单，下次开仓会自动设逐仓")
                    return OrderResult(False, sym, direction,
                                       error=f"无法切换逐仓（有持仓/挂单）: {e}")
                raise
            self.c.set_leverage(sym, sig.leverage)

            order = self.c.market_order(sym, side, qty, coid_open)

            # 成交价/成交量必须严格解析：
            # 币安偶发返回 "0" 时，用 `or` 会误判成「全部成交」，
            # 结果挂上止损止盈却根本没有仓位，或者按错误数量挂单
            filled = _num(order.get("executedQty"))
            # 2026-12-01：avgPrice 拿不到时回退当前 mark，不能用 ref_price——
            # ref_price 优先是「信号给的入场价」，可能是几小时前的旧价，
            # 拿它当成交价会让保本/止损按错误成本算。mark 至少贴近真实成交。
            avg = _num(order.get("avgPrice"))
            if avg <= 0:
                # 2026-12-21 修复：币安偶发 RESULT 回执缺 avgPrice（BLESS 那笔就是这样）。
                # 旧代码直接回退 mark → 二次滑点校验算的还是「mark vs 信号价」，
                # 等于把第一次校验重复一遍，真实成交滑点完全没被拦住。
                # 现在主动按 coid 查订单真实均价（权重1），查不到才回退 mark 并告警。
                try:
                    _od = self.c.get_order(sym, coid_open) or {}
                    avg = _num(_od.get("avgPrice")) or _num(_od.get("price"))
                except Exception as _oe:
                    log.warning("%s 查订单均价失败(%s)，无法精确校验成交滑点", sym, _oe)
                    avg = 0.0
            if avg <= 0:
                log.warning("%s 订单回执/查询均无成交均价，回退标记价 %.6g 记账"
                            "（二次滑点校验退化为重复首检）", sym, mark)
                avg = mark

            if filled <= 0:
                log.error("%s 市价单未成交 executedQty=%r，不挂保护单",
                          sym, order.get("executedQty"))
                self._alert(f"❌ {sym} 市价单未成交（executedQty={order.get('executedQty')}），"
                            f"请手动检查")
                return OrderResult(False, sym, direction,
                                   error="市价单未成交（executedQty=0）")

            # 部分成交：实际仓位比预期少，后面挂止损必须用实际数量
            if filled < qty * 0.95:
                log.warning("%s 部分成交 %.6g / 预期 %.6g（%.0f%%）",
                            sym, filled, qty, filled / qty * 100)
                self._alert(f"⚠️ {sym} 部分成交：实际 {filled:.6g} / 预期 {qty:.6g}")

            # 滑点告警：成交价偏离标记价超过 2%，说明流动性差或价格剧烈波动
            if mark > 0 and abs(avg - mark) / mark > 0.02:
                log.warning("%s 滑点偏大：标记价 %.6g → 成交价 %.6g（%+.2f%%）",
                            sym, mark, avg, (avg - mark) / mark * 100)
                self._alert(f"⚠️ {sym} 滑点 {(avg - mark) / mark * 100:+.2f}%\n"
                            f"   标记价 {mark:.6g} → 成交价 {avg:.6g}")

            # 2026-12-18：二次滑点校验。下单前用标记价拦了一道，但市场单真正
            # 成交价仍可能偏离信号价（低流动性/瞬间插针）。BLESS 当时标记价
            # 正常、成交滑点 3.91%，用户口径是「滑点>1%不下单」——这里按实际
            # 成交价再判一次，超线立即撤单+市价平仓，绝不留下超限仓位。
            # 2026-12-22：回执缺 avgPrice 时上面已主动查真实成交均价，
            # 二次校验按真实均价生效；只有查询也失败才回退 mark（前面已告警）。
            # 旧文案一律说「按标记价记账/无法二次校验」，与 12-21 修复后的
            # 实际行为矛盾，会误导排查，这里改成准确反映均价来源。
            if not _num(order.get("avgPrice")):
                log.info("%s 成交回执缺 avgPrice，已按订单查询均价 %.6g "
                         "做二次滑点校验（查不到才回退标记价）", sym, avg)
            if (_max_slip > 0 and self.strict_price_check and sig.entry
                    and avg > 0):
                _fill_slip = abs(avg - sig.entry) / sig.entry * 100
                if _fill_slip > _max_slip:
                    log.error("🚫 %s 成交滑点超限：信号价 %.6g → 成交价 %.6g（%.2f%% > %.1f%%），"
                              "立即平仓", sym, sig.entry, avg, _fill_slip, _max_slip)
                    _slip_dir = "做多" if direction == "long" else "做空"
                    self._critical(
                        f"🚫 {sym} 开仓滑点超限，正在平掉这一笔\n"
                        f"   原因：成交价偏离信号价 {_fill_slip:.2f}%，超过 {_max_slip:.1f}% 上限（防追高）\n"
                        f"   方向：{_slip_dir}｜信号价 {sig.entry:.6g} → 实际成交价 {avg:.6g}\n"
                        f"   处理：自动市价平仓，不保留该仓位",
                        key=f"slip_exit_{sym}")
                    try:
                        self.c.cancel_all(sym)
                        _em = self.c.market_order(
                            sym, "SELL" if side == "BUY" else "BUY", filled,
                            _coid("SLIP", sig), reduce_only=True)
                        if not _em or not _em.get("orderId"):
                            raise RuntimeError(f"滑点超限平仓未返回有效 orderId: {_em}")
                        self._critical(
                            f"✅ {sym} 滑点超限已平仓完毕，无需人工处理\n"
                            f"   本笔已全部平掉、不留持仓；仅有少量手续费/买卖价差损耗，"
                            f"不影响后续开仓",
                            key=f"slip_exit_ok_{sym}")
                    except Exception as e2:
                        self._critical(
                            f"[严重] {sym} 滑点超限后平仓失败: {e2}，请立刻手动处理！",
                            key=f"slip_exit_fail_{sym}")
                    return OrderResult(
                        False, sym, direction, filled, avg, avg * filled,
                        avg * filled / max(1, sig.leverage),
                        error=f"成交滑点 {_fill_slip:.2f}% > {_max_slip:.1f}% 上限，已平仓")

            actual_notional = avg * filled
            actual_margin = actual_notional / max(1, sig.leverage)
            log.info("开仓成功 %s %s qty=%s avg=%s", sym, side, filled, avg)

            # 用实际成交价重算兜底价位，保证 7% 就是相对成交价的 7%
            if provisional:
                prov_sl, prov_tp = calc_prov(avg)
                log.info("兜底价位按成交价 %s 重算：SL %s / TP %s", avg, prov_sl, prov_tp)

            # 2026-12-18：频道自带止损也要过 7% 上限。之前只夹在
            # amend_protection()，频道不再发 TPSL 时首挂就是宽止损
            # （BLESS -10.79%），等于上限没生效。
            prov_sl = self._clamp_sl_loss_side(prov_sl, direction, avg, sym)

            # ---------- 7. 挂保护单（双向）----------
            sl_id = tp_id = ""
            try:
                # 价位有效性检查：避免挂上就立即触发
                mark = self.c.get_mark_price(sym)
                if direction == "short":
                    sl_ok = prov_sl > mark
                    tp_ok = prov_tp < mark
                else:
                    sl_ok = prov_sl < mark
                    tp_ok = prov_tp > mark

                if not sl_ok:
                    self._critical(
                        f"⚠️ {sym} 止损价 {prov_sl:.6g} 已在当前价 {mark:.6g} 的错误一侧，"
                        f"跳过挂单（价格已穿越止损位，请立即人工确认）",
                        key=f"sl_side_{sym}")
                else:
                    r = self.c.stop_loss(sym, pos_side, prov_sl, coid_sl)
                    sl_id = str(r.get("orderId", ""))

                # 没有止损保护 = 裸仓，必须平掉
                if not sl_id:
                    raise BinanceError(-1, "止损单未能挂上，拒绝留裸仓")

                # 止盈失败不致命：止损已经生效，仓位仍有保护。
                # 绝不能因为止盈挂不上就把仓位平掉（白付手续费、丢单）
                if not tp_ok:
                    log.info("%s 止盈价 %s 已在当前价 %s 错误一侧，跳过", sym, prov_tp, mark)
                else:
                    try:
                        r = self.c.take_profit(sym, pos_side, prov_tp, coid_tp)
                        tp_id = str(r.get("orderId", ""))
                    except BinanceError as e:
                        log.error("%s 止盈挂单失败（止损已生效，仓位仍受保护）: %s", sym, e)
                        self._critical(f"⚠️ {sym} 止盈挂单失败：{e}\n"
                                       f"   止损已生效，仓位有保护；收到真实止盈止损后会重挂",
                                       key=f"open_tp_{sym}")

            # 2026-12-07：必须捕获【所有】异常。旧版只 catch BinanceError，
            # 而 get_mark_price() 的 requests.ConnectionError、字段畸形的
            # KeyError/TypeError 都会逃出 open() → 仓位已开、保护没挂、
            # 也不紧急平仓 = 裸仓。BinanceError 是 Exception 子类，原路径不变。
            except Exception as e:
                log.error("保护单挂单失败 %s，紧急平仓", e)
                self._critical(f"[紧急] {sym} 保护单失败 {e}，正在平仓",
                               key=f"protect_{sym}")
                try:
                    self.c.cancel_all(sym)
                    _em = self.c.market_order(sym, "SELL" if side == "BUY" else "BUY",
                                              filled, _coid("EM", sig), reduce_only=True)
                    # 2026-12-03：必须确认 orderId，否则「返回但没下单」会被
                    # 当成平仓成功、发假邮件，实际仓位裸奔。
                    if not _em or not _em.get("orderId"):
                        raise RuntimeError(f"紧急平仓未返回有效 orderId: {_em}")
                    # 2026-12-01：紧急平仓是重大事件，成功也要发邮件（TG没配时
                    # 用户只靠邮件）。以前只走 _alert（只发TG）。
                    self._critical(f"✅ {sym} 因保护单失败已紧急平仓（请核对盈亏）",
                                   key=f"emerg_ok_{sym}")
                except Exception as e2:
                    self._critical(f"[严重] {sym} 紧急平仓也失败: {e2}，请立刻手动处理！",
                                   key=f"emerg_{sym}")
                return OrderResult(False, sym, direction, filled, avg,
                                   actual_notional, actual_margin,
                                   error=f"保护单失败: {e}")

            # ---------- 8. 记录 ----------
            # 2026-12-14：先把同币遗留的旧 pending 结掉再覆盖。
            # 旧仓被交易所止盈/止损单平掉后，巡检要等 pos_check_interval
            # （默认 3 小时）才会补记盈亏；这期间同币又来开仓信号，
            # 下面的 pending.add 会用新的 created_at 覆盖旧记录 →
            # 旧那笔的盈亏永远补记不上 → 连亏/日亏统计少一笔，
            # 熔断该触发时不触发。走到这里说明 check_open 已确认该币
            # 无实际持仓，所以旧记录必然是「已了结但未对账」。
            self._settle_stale_pending(sym, equity)

            # 结构化单行日志：一行一笔，方便 grep 和事后对账
            log.info(
                "开仓成交 | %s %s | 数量 %s | 成交价 %.6g | 名义 %.2fU | 保证金 %.2fU | "
                "%dx | SL %.6g | TP %.6g | 订单 %s | coid %s | 保护 %s | 信号 %s",
                sym, direction.upper(), filled, avg, actual_notional, actual_margin,
                sig.leverage, prov_sl, prov_tp, order.get("orderId"), coid_open,
                "兜底" if provisional else "完整", sig.signal_id)

            if provisional:
                self.pending.add(sym, {
                    # 2026-12-11：开仓必须显式新时间戳——同币旧仓 pending
                    # 残留时，protected 开仓会被 add() 误判成改单、继承旧
                    # created_at → record_trade_once 用旧key把新仓盈亏吞掉。
                    "created_at": datetime.now().isoformat(timespec="microseconds"),
                    "status": "provisional",
                    "direction": direction, "entry": avg, "qty": filled,
                    "provisional_sl": prov_sl, "provisional_tp": prov_tp,
                    "leverage": sig.leverage,
                    "sl_order_id": sl_id, "tp_order_id": tp_id,
                    "light": bool(sig.light),
                })
                self._alert(
                    f"🟡 开仓 {sym} {direction.upper()} {filled} @ {avg:.6g}\n"
                    f"   名义 {actual_notional:.2f}U | 保证金 {actual_margin:.2f}U ({sig.leverage}x)\n"
                    f"   兜底 SL {prov_sl:.6g} (id {sl_id}) | TP {prov_tp:.6g} (id {tp_id})\n"
                    f"   订单 {order.get('orderId')} | coid {coid_open} | 信号 {sig.signal_id}\n"
                    f"   ⏳ 等待真实止盈止损，收到后执行 amend"
                )
            else:
                # 开仓信号自带真实止盈止损：也必须写 pending，否则
                # 后续 TPSL 改单 / TP1 到达移动止损 / 巡检清理全部失效
                # （频道偶尔会把方向和价位写在一条消息里）
                self.pending.add(sym, {
                    # 2026-12-11：同上——protected 开仓显式新时间戳，
                    # 防继承旧仓 created_at 导致盈亏漏记。
                    "created_at": datetime.now().isoformat(timespec="microseconds"),
                    "status": "protected",
                    "direction": direction, "entry": avg, "qty": filled,
                    "tp": prov_tp, "sl": prov_sl,
                    "tp_all": list(sig.tp_all or ([prov_tp] if prov_tp else [])),
                    "leverage": sig.leverage,
                    "sl_order_id": sl_id, "tp_order_id": tp_id,
                    "light": bool(sig.light),
                })
                self._alert(
                    f"✅ 开仓 {sym} {direction.upper()} {filled} @ {avg:.6g}\n"
                    f"   名义 {actual_notional:.2f}U | 保证金 {actual_margin:.2f}U ({sig.leverage}x)\n"
                    f"   SL {prov_sl:.6g} (id {sl_id}) | TP {prov_tp:.6g} (id {tp_id})\n"
                    f"   {self.risk.summary()}"
                )

            # 开仓推送 + 余额跨档提醒（dry-run 不发）
            self._notify_open(sym, direction, filled, avg, actual_notional,
                              actual_margin, prov_sl, prov_tp,
                              sig.leverage, provisional)
            self._check_balance(f"开仓 {sym} {direction.upper()} {filled}")

            return OrderResult(True, sym, direction, filled, avg, actual_notional,
                               actual_margin, sl_id, tp_id, provisional=provisional)

        except RiskRejected as e:
            _msg = str(e)
            # 2026-12-09：用户改口径——不满仓正常开新仓，满仓才要提醒
            # 手动平仓。关掉 skip_new_if_position_open 后，满仓由风控
            # max_open_positions 拦，但原来只走 _alert（只发TG，用户没配
            # TG=静默）。满仓必须走 _critical 发邮件提醒。
            if "持仓数" in _msg and "上限" in _msg:
                self._critical(
                    f"🛑 已满仓，新开仓信号已跳过（{sym} {direction}）\n"
                    f"   {_msg}\n"
                    f"   若要继续跟单，请先手动平掉一个仓位："
                    f"python main.py positions",
                    key="max_positions_reached")
            else:
                self._alert(f"⛔ 风控拒单 {sym} {direction}: {_msg}")
            return OrderResult(False, sym, direction, error=f"风控: {_msg}")
        except BinanceError as e:
            self._alert(f"❌ 下单失败 {sym} {direction}: {e}")
            return OrderResult(False, sym, direction, error=str(e))
        except Exception as e:
            log.exception("下单异常")
            self._alert(f"❌ 下单异常 {sym}: {e}")
            return OrderResult(False, sym, direction, error=str(e))

    # ------------------------------------------------------------------
    def _settle_stale_pending(self, sym: str, equity: float):
        """开新仓前，把同币遗留的旧 pending 结掉（补记盈亏）。

        只有「旧仓已被交易所条件单平掉、巡检还没轮到、同币又来了新信号」
        这一种情况会命中；此时 pending 里还躺着旧记录，如果直接 add 覆盖，
        旧那笔盈亏就永远进不了连亏/日亏统计。
        没有旧记录时立刻返回，零 API 开销。
        """
        prev = self.pending.get(sym) or {}
        old_ca = prev.get("created_at")
        if not old_ca:
            return
        try:
            created_ms = int(datetime.fromisoformat(old_ca).timestamp() * 1000) - 5000
        except Exception:
            return
        try:
            pnl = self.c.get_realized_pnl(sym, created_ms)
        except Exception as e:
            log.warning("%s 旧仓盈亏补记失败（不影响新仓）: %s", sym, e)
            return
        if pnl == 0.0:
            return
        try:
            if self.risk.record_trade_once(
                    str(old_ca), pnl, equity,
                    count_as_loss=not bool(prev.get("cost_exit"))):
                log.info("🧾 %s 旧仓（开仓 %s）已了结但未对账，"
                         "开新仓前补记盈亏 %+.2fU", sym, old_ca, pnl)
                self._alert(f"📊 {sym} 旧仓已了结，开新仓前补记盈亏 {pnl:+.2f}U"
                            f"（风控统计已更新）")
        except Exception as e:
            log.warning("%s 旧仓盈亏入账失败: %s", sym, e)

    def _emergency_close(self, sym: str, pos_side: str, qty: float,
                         prefix: str = "EM") -> bool:
        """保护单挂不上时的紧急市价平仓。返回是否成功。"""
        try:
            self.c.cancel_all(sym)
        except Exception as e:
            # 撤单失败不能阻止平仓
            log.warning("%s 紧急平仓前撤单失败（继续平仓）: %s", sym, e)
        try:
            close_side = "SELL" if pos_side.upper() == "LONG" else "BUY"
            coid = f"{prefix}{int(time.time() * 1000) % 10 ** 10}"
            _r = self.c.market_order(sym, close_side, qty, coid, reduce_only=True)
            # 2026-12-03：market_order 返回但 orderId 为空 = 没真正下单，
            # 以前当成功 → 删 pending + 发「已平仓」邮件，实际仓位裸奔无人知。
            if not _r or not _r.get("orderId"):
                raise RuntimeError(f"紧急平仓未返回有效 orderId: {_r}")
            self.pending.remove(sym)
            # 2026-12-01：紧急平仓成功也要发邮件（TG 没配时用户只靠邮件）
            self._critical(f"✅ {sym} 因保护单失败已紧急平仓（请核对盈亏）",
                           key=f"emerg_ok_{sym}")
            return True
        except Exception as e:
            self._critical(f"[严重] {sym} 紧急平仓也失败: {e}，请立刻手动处理！",
                           key=f"emerg_{sym}")
            return False

    def amend_protection(
        self,
        symbol: str,
        tp_price: Optional[float] = None,
        sl_price: Optional[float] = None,
        tp_all: Optional[List[float]] = None,
        relaxed: bool = False,
    ) -> OrderResult:
        """
        阶段 2：收到真实止盈止损后替换兜底单。

        只给一边时，另一边沿用现有挂单的价位（不会被误撤掉）。
        流程：查现有单 → 撤全部 → 重挂 SL/TP
        """
        sym = symbol.upper()
        try:
            positions = self.c.get_positions(sym)
            # 2026-12-11：查不到持仓时【必须 fresh 重查一次】再决定清理。
            # get_positions(sym) 会命中 1.5 秒前的全量缓存，刚开的仓可能
            # 还没进缓存 → 误判无仓 → cancel_all 撤掉止损止盈单 + 删 pending
            # → 仓位裸奔、后续 TP 通知全被忽略（实盘 TAG 事故）。
            if not positions:
                try:
                    positions = self.c.get_positions(sym, fresh=True)
                    if positions:
                        log.info("ℹ️ %s 首次查无持仓但 fresh 重查有仓 "
                                 "（缓存滞后），继续改单，未撤任何保护单", sym)
                except TypeError:
                    pass   # 老客户端不支持 fresh，用原结果
            # dry-run 下真实持仓为空，回退到虚拟持仓
            if not positions and self.dry_run:
                positions = [p for p in self.dry.all() if p.get("symbol") == sym]
            if not positions:
                # fresh 重查仍无仓 = 真被条件单平掉了，残留挂单才清掉
                log.warning("🗑️ %s 改单时查无持仓（含 fresh 重查）→ 判定已平仓："
                            "撤残留保护单并清理 pending（仓位变动）", sym)
                try:
                    self.c.cancel_all(sym)
                except Exception:
                    pass
                self.pending.remove(sym)
                return OrderResult(False, sym, "", error="无持仓，无需改单")
            if len(positions) > 1:
                return OrderResult(
                    False, sym, "",
                    error=f"{sym} 检测到 {len(positions)} 个持仓（双向持仓模式），"
                          f"本程序只支持单向持仓，请先在币安切换为单向")

            p = positions[0]
            pos_side = p["side"]
            direction = pos_side.lower()
            entry = p["entry"]

            # 2026-12-18（用户口径）：止损上限。抽成方法，开仓首挂与改单共用；
            # 补读旧单的回退路径后面还要再夹一次，避免宽止损从后门进来。
            sl_price = self._clamp_sl_loss_side(sl_price, direction, entry, sym)

            # ===== 2026-12-08 轻量路径：只移动止损（TP 不变）=====
            # 一次完整 amend 要 242 权重（查algo40+撤SL40+撤TP40+确认41+
            # 挂SL40+挂TP40）。两个 bot 同出口 IP、权重按 IP 合并，频道
            # 频繁发 TPSL/TP1/TP2 时极易把 IP 权重打满（实测刷到 5000）。
            # 移损（TP 不变）只需「撤旧SL→挂新SL」= 80 权重，省 162。
            _info = self.pending.get(sym) or {}
            _cur_tp = _info.get("tp")
            _cur_sl_id = _info.get("sl_order_id")
            _tp_same = bool(_cur_tp) and (
                tp_price is None
                or abs(float(tp_price) - float(_cur_tp)) < 1e-12)
            if (sl_price and _cur_sl_id and _tp_same and not self.dry_run):
                # 基本方向校验：SL 不能在现价的错误一侧（会立即触发）
                _mk = 0.0
                try:
                    _mk = self.c.get_mark_price(sym)
                except Exception:
                    pass
                _ok_side = True
                if _mk > 0:
                    if direction == "long" and sl_price >= _mk * 0.9995:
                        _ok_side = False
                    if direction == "short" and sl_price <= _mk * 1.0005:
                        _ok_side = False
                if _ok_side and self.c.cancel_algo(sym, _cur_sl_id):
                    try:
                        _stamp = (f"{int(time.time() * 1000) % 10 ** 10}"
                                  f"{os.urandom(1).hex()}")
                        _r = self.c.stop_loss(sym, pos_side, sl_price,
                                              f"SL{_stamp}")
                        _nid = str(_r.get("orderId", ""))
                        if _nid:
                            self.pending.add(sym, {
                                **_info, "status": "protected",
                                "sl": sl_price, "sl_order_id": _nid,
                            })
                            # 注意：Executor 没有 self.stats（那是 Trader 的），
                            # 这里不能统计，只打日志（调用方从返回值计数）。
                            log.info("移损(轻量) %s %s | SL %.6g → %.6g | "
                                     "id=%s | 只动SL，省约162权重",
                                     sym, direction.upper(),
                                     float(_info.get("sl") or 0), sl_price, _nid)
                            return OrderResult(
                                True, sym, direction, abs(p["amount"]),
                                p["mark"], sl_order_id=_nid,
                                tp_order_id=str(_info.get("tp_order_id") or ""))
                    except Exception as e:
                        log.warning("轻量移损挂新SL失败(%s)，回退完整流程", e)
                # 轻量路径未成功 → 继续走下面的完整流程（安全兜底）

            # 只给一边时，从现有挂单里取另一边的价位
            if tp_price is None or sl_price is None:
                try:
                    # 2026-12-14：必须 strict=True。非 strict 时 algo 查询失败会被
                    # 吞掉、只返回普通单 → tp_price 仍是 None → 下面 cancel_all
                    # 把真实止盈撤掉，`if tp_price:` 为假又不补挂，日志还写「成交」
                    # → 仓位永久只剩止损，用户完全无感。
                    # 查不清就中止改单，什么都不撤，保持现状。
                    for o in self.c.get_open_orders(sym, strict=True):
                        if o.get("type") == "TAKE_PROFIT_MARKET" and tp_price is None:
                            tp_price = float(o["stopPrice"])
                        elif o.get("type") == "STOP_MARKET" and sl_price is None:
                            sl_price = float(o["stopPrice"])
                except Exception as e:
                    log.error("%s 读取现有挂单失败，中止改单（不撤任何保护单）: %s",
                              sym, e)
                    return OrderResult(False, sym, direction,
                                       error=f"读取现有挂单失败，已中止改单: {e}")

            # 2026-12-14：交易所查不到止盈价时，用本地记录的 tp 兜底。
            # 撤单后如果不重挂，仓位就只剩止损了。
            if tp_price is None:
                _ptp = (self.pending.get(sym) or {}).get("tp")
                if _ptp:
                    tp_price = float(_ptp)
                    log.info("%s 交易所查不到止盈单，按本地记录补挂 %.8g", sym, tp_price)

            # 从交易所/本地补读出来的止损同样要过 7% 上限
            sl_price = self._clamp_sl_loss_side(sl_price, direction, entry, sym)

            if tp_price and sl_price and self.strict_price_check:
                if relaxed:
                    # 移动止损：止损已经进到盈利区，只要求它在止盈的正确一侧
                    if direction == "short" and not (tp_price < sl_price):
                        return OrderResult(False, sym, direction,
                                           error=f"空单移动止损不合理 tp={tp_price} sl={sl_price}")
                    if direction == "long" and not (sl_price < tp_price):
                        return OrderResult(False, sym, direction,
                                           error=f"多单移动止损不合理 tp={tp_price} sl={sl_price}")
                    # 2026-12-08：还必须确认止损不在现价错误一侧，否则挂出
                    # 立即触发（-2021），白烧 242 权重（旧单已撤、新单被拒）。
                    # 轻量路径已拦，但 fallback 到完整流程时会漏，这里补上。
                    try:
                        _mk2 = self.c.get_mark_price(sym)
                    except Exception:
                        _mk2 = 0.0
                    if _mk2 > 0:
                        if direction == "long" and sl_price >= _mk2 * 0.9995:
                            return OrderResult(
                                False, sym, direction,
                                error=f"多单止损 {sl_price:.6g} 已在现价 "
                                      f"{_mk2:.6g} 上方，会立即触发，拒绝改单")
                        if direction == "short" and sl_price <= _mk2 * 1.0005:
                            return OrderResult(
                                False, sym, direction,
                                error=f"空单止损 {sl_price:.6g} 已在现价 "
                                      f"{_mk2:.6g} 下方，会立即触发，拒绝改单")
                else:
                    # 初次挂单：止损必须在入场价外侧
                    if direction == "long" and not (sl_price < entry < tp_price):
                        return OrderResult(False, sym, direction,
                                           error=f"多单价位不合理 entry={entry} sl={sl_price} tp={tp_price}")
                    if direction == "short" and not (tp_price < entry < sl_price):
                        return OrderResult(False, sym, direction,
                                           error=f"空单价位不合理 entry={entry} sl={sl_price} tp={tp_price}")
                    # 2026-12-14：非 relaxed 分支也必须校验【现价侧】。
                    # 只比 entry 会放过「相对入场是正确一侧、但已被现价穿过」
                    # 的价位（多单 entry 100 / 现价 96 / 新止损 96.5）：
                    # 校验通过 → cancel_all 撤掉旧止损 → 新单 -2021 立即触发被拒
                    # → 回滚再挂旧止损（白烧 240+ 权重）。行情快时这段来回
                    # 还可能撞上价格继续走，最终只能紧急市价平仓。
                    try:
                        _mk3 = self.c.get_mark_price(sym)
                    except Exception:
                        _mk3 = 0.0
                    if _mk3 > 0:
                        if direction == "long" and sl_price >= _mk3 * 0.9995:
                            return OrderResult(
                                False, sym, direction,
                                error=f"多单止损 {sl_price:.6g} 已在现价 "
                                      f"{_mk3:.6g} 上方，会立即触发，拒绝改单")
                        if direction == "short" and sl_price <= _mk3 * 1.0005:
                            return OrderResult(
                                False, sym, direction,
                                error=f"空单止损 {sl_price:.6g} 已在现价 "
                                      f"{_mk3:.6g} 下方，会立即触发，拒绝改单")
                    # 距离校验：频道笔误（止损多打一个 0）会挂出永远不触发的止损，
                    # 等于完全没有保护，必须在挂单前拦掉
                    for label, price, hi in (("止损", sl_price, 0.25),
                                             ("止盈", tp_price, 0.60)):
                        dist = abs(price - entry) / entry
                        if dist <= 0.005:
                            return OrderResult(
                                False, sym, direction,
                                error=f"{label}价 {price:.6g} 距入场价 {entry:.6g} "
                                      f"仅 {dist*100:.2f}%，太近会被立即触发，拒绝改单")
                        if dist > hi:
                            return OrderResult(
                                False, sym, direction,
                                error=f"{label}价 {price:.6g} 距入场价 {entry:.6g} "
                                      f"为 {dist*100:.1f}%，超过 {hi*100:.0f}% 上限，"
                                      f"疑似写错，拒绝改单")

            if not sl_price:
                return OrderResult(False, sym, direction,
                                   error="缺少止损价且无法从现有挂单读取，拒绝执行（避免裸仓）")

            if self.dry_run:
                self._alert(
                    f"[DRY-RUN] amend {sym} {direction.upper()} "
                    f"SL {sl_price} TP {tp_price or '无'}（entry {entry:.6g}）"
                )
                self.pending.add(sym, {
                    "status": "protected", "direction": direction,
                    "entry": entry, "qty": abs(p["amount"]),
                    "tp": tp_price, "sl": sl_price,
                    "tp_all": tp_all or ([tp_price] if tp_price else []),
                    "light": bool((self.pending.get(sym) or {}).get("light")),
                })
                return OrderResult(True, sym, direction, abs(p["amount"]), p["mark"],
                                   dry_run=True)

            # 记下旧保护价：新单挂失败时用它回滚，避免「旧单已撤、新单没挂上」的裸仓
            old = self.pending.get(sym) or {}
            old_sl = old.get("sl") or old.get("provisional_sl")

            try:
                self.c.cancel_all(sym)
            except Exception as e:
                # cancel_all 内部已吞掉单次撤单失败，这里只兜网络类异常
                log.warning("%s 撤旧保护单异常（继续确认）: %s", sym, e)

            # 轮询确认撤单真的生效。没确认就挂新单 = 同一币两个止损单，
            # 旧单一触发平仓，新单变孤儿；下次开仓还可能被它误触发
            cancelled = False
            confirm_error = None
            remaining = []
            try:
                # 6 次 × 0.4s = 2.4 秒，比原来 10 次 × 0.2s 少 4 个请求（省权重）
                for _i in range(6):
                    # strict：algo 查询失败必须抛，不能把「查不到」当成「已撤干净」
                    remaining = list(self.c.get_open_orders(sym, strict=True) or [])
                    # 2026-12-08：[CANCEL_DIAG] 每轮确认打印剩余挂单详情，
                    # 定位「撤单报成功但确认时 STOP_MARKET 还在」的根因。
                    log.warning("[CANCEL_DIAG] %s 撤单确认第%d轮 剩余%d张: %s",
                                sym, _i + 1, len(remaining),
                                [{k: o.get(k) for k in
                                  ("type", "stopPrice", "algoId",
                                   "clientAlgoId", "status", "side")}
                                 for o in remaining[:8]])
                    if not remaining:
                        cancelled = True
                        break
                    # 2026-11-29：cancel_all 可能只撤掉一部分（止损撤了、止盈没撤）。
                    # 以前只要「还有挂单」就放弃改单 → 止损已撤、新止损没挂上
                    # = 下方裸仓。改为：只看剩余里有没有 STOP_MARKET（止损），
                    # 只剩止盈时继续挂新止损。
                    if not any(str(o.get("type") or "").upper() == "STOP_MARKET"
                               for o in remaining):
                        log.warning("%s 止损已撤干净（剩余只有止盈 %d 张），"
                                    "继续挂新止损避免裸仓", sym, len(remaining))
                        cancelled = True
                        break
                    time.sleep(0.4)
            except Exception as e:
                confirm_error = e
                log.warning("[CANCEL_DIAG] %s 撤单确认查询失败 %s: %s",
                            sym, type(e).__name__, e)

            if not cancelled and not confirm_error:
                # 查询成功、且止损确实还在 → 旧保护仍在，放弃改单是安全的
                log.error("%s 撤旧保护单未确认（仍有止损挂单），拒绝挂新单", sym)
                # 2026-12-08：这是持续状态，60秒限流挡不住每隔一分钟再发一封。
                # 同一币只告警一次，直到下次成功撤单确认才清除。
                if sym not in self._cancel_unconfirmed_warned:
                    self._cancel_unconfirmed_warned.add(sym)
                    self._critical(f"⚠️ {sym} 撤旧保护单未确认，已放弃本次改单\n"
                                   f"   当前仍是旧保护单，请手动检查挂单",
                                   key=f"cancel_{sym}")
                else:
                    log.debug("%s 撤旧未确认告警已发过，本轮不重复", sym)
                return OrderResult(False, sym, direction,
                                   error="撤旧保护单未确认，拒绝挂新单避免重复")

            if cancelled:
                self._cancel_unconfirmed_warned.discard(sym)
            if confirm_error:
                # 查询失败 ≠ 旧单还在：旧单可能已经被撤掉，仓位此刻可能裸奔。
                # 不能在这里直接 return（之前就是误判成「旧单还在」导致裸仓），
                # 继续往下挂新止损；万一旧单还在，最多多一张，不会双倍平仓。
                log.error("%s 撤单结果无法确认（%s），立即挂新止损兜底", sym, confirm_error)

            # 单号唯一到毫秒 + 随机后缀：同一毫秒内两次改单也不会撞 -4116
            stamp = f"{int(time.time() * 1000) % 10 ** 10}{os.urandom(1).hex()}"
            sl_id = ""
            try:
                r = self.c.stop_loss(sym, pos_side, sl_price, f"SL{stamp}")
                sl_id = str(r.get("orderId", ""))
                if not sl_id:
                    raise BinanceError(-1, "止损单未返回 orderId，视为失败")
            except Exception as e:
                # 旧单已撤、新单没挂上 = 裸仓。先用旧止损价回滚，再不行就紧急平仓
                log.error("%s 新止损挂单失败（旧单已撤），尝试回滚旧止损 %s: %s",
                          sym, old_sl, e)
                if old_sl:
                    try:
                        r2 = self.c.stop_loss(sym, pos_side, old_sl, f"SLR{stamp}")
                        sl_id = str(r2.get("orderId", ""))
                        if sl_id:
                            # 2026-12-14：回滚成功必须把新 sl_id 写回 pending。
                            # 旧版 pending.sl_order_id 还指向【已被撤掉的旧单】，
                            # 下次轻量移损拿旧 id 去撤 → 撤不掉回滚单 →
                            # 再挂一张 = 双止损（触发一个平仓、另一个变孤儿）。
                            _p = self.pending.get(sym) or {}
                            if _p:
                                _p["sl_order_id"] = sl_id
                                _p["sl"] = old_sl
                                self.pending.add(sym, _p)
                            # cancel_all 把止盈也一起撤了——回滚路径只补了止损，
                            # 不补止盈 = 仓位没有止盈保护。补挂回原 tp。
                            _old_tp = old.get("tp") or old.get("provisional_tp")
                            _tp_restored = ""
                            if _old_tp:
                                try:
                                    _r3 = self.c.take_profit(
                                        sym, pos_side, _old_tp, f"TPR{stamp}")
                                    _tp_restored = str(_r3.get("orderId", ""))
                                    if _tp_restored and _p:
                                        _p2 = self.pending.get(sym) or {}
                                        _p2["tp_order_id"] = _tp_restored
                                        self.pending.add(sym, _p2)
                                    log.info("%s 回滚时补挂止盈成功 %.6g id=%s",
                                             sym, _old_tp, _tp_restored)
                                except Exception as e3:
                                    log.error("%s 回滚时补挂止盈失败: %s", sym, e3)
                            self._critical(
                                f"⚠️ {sym} 新止损挂单失败，已回滚到旧止损 {old_sl:.6g}"
                                f"{'，止盈已补挂' if _tp_restored else '（止盈补挂失败，请手动检查）'}\n"
                                f"   原因：{e}\n"
                                f"   本次改单未生效，请检查价位后重试",
                                key=f"amend_sl_{sym}")
                    except Exception as e2:
                        log.error("%s 回滚旧止损也失败: %s", sym, e2)
                if not sl_id:
                    log.error("%s 止损彻底挂不上，紧急平仓", sym)
                    self._critical(f"[紧急] {sym} 改单后无法挂上止损，正在平仓",
                                   key=f"amend_emerg_{sym}")
                    self._emergency_close(sym, pos_side, abs(p["amount"]), "AME")
                    return OrderResult(False, sym, direction, abs(p["amount"]), p["mark"],
                                       error=f"止损挂单失败且回滚失败: {e}")
                return OrderResult(False, sym, direction, abs(p["amount"]), p["mark"],
                                   sl_order_id=sl_id,
                                   error=f"新止损挂单失败，已回滚旧止损: {e}")

            tp_id = ""
            tp_err = ""
            if tp_price:
                try:
                    r = self.c.take_profit(sym, pos_side, tp_price, f"TP{stamp}")
                    tp_id = str(r.get("orderId", ""))
                    if not tp_id:
                        tp_err = "止盈单未返回 orderId"
                except Exception as e:
                    # 止盈挂不上不算致命：止损还在，仓位仍受保护。
                    # 不能因为止盈失败就把已经挂好的止损撤掉
                    tp_err = str(e)
                    log.error("%s 止盈挂单失败（止损已挂上）: %s", sym, tp_err)

            # 不删记录：改成「已保护」并保存全部目标价，
            # 后面 TP1/TP2 到达时要靠它把止损提上来
            # 止盈没挂上时不能记 tp，否则本地状态与交易所不一致
            self.pending.add(sym, {
                "status": "protected",
                "direction": direction,
                "entry": entry,
                "qty": abs(p["amount"]),
                "light": bool((self.pending.get(sym) or {}).get("light")),
                "tp": tp_price if tp_id else None,
                "sl": sl_price,
                # tp_all 是「目标价清单」，和 TP 单是否挂上无关：
                # 即使这次止盈没挂上，价格到 TP1 也要把止损提上来，
                # 清空会导致后续 TP1/TP2 全被当成「目标价不全」忽略
                "tp_all": tp_all or ([tp_price] if tp_price else []),
                # 2026-12-08：保存新单号，下次移损若 TP 不变可走「只动 SL」
                # 轻量路径（省 openAlgoOrders 40 + 撤TP 40 + 挂TP 40 = 120 权重）。
                "sl_order_id": sl_id or "",
                "tp_order_id": tp_id or "",
            })

            sl_delta = (sl_price - entry) / entry * 100
            tp_delta = ((tp_price - entry) / entry * 100) if tp_price else 0.0
            # 2026-12-07：百分比统一用「相对入场的盈亏方向」（abs），
            # 做多/做空都显示对持仓有利的正数。旧版日志用 abs 显示 +14.45%，
            # 通知用带符号 tp_delta 显示 -14.45%，同一笔自相矛盾。
            sl_pct = abs(sl_delta)
            tp_pct = abs(tp_delta)
            _res = "部分成功(止盈未挂上)" if tp_err else "成交"
            # 2026-12-07：止盈失败时不能先打「改单成交/已更新」成功日志，
            # 否则用户看到 id= 空还显示「已更新」，与紧随的失败告警矛盾。
            log.info(
                "改单%s | %s %s | 入场 %.6g | 止损 %.6g (%+.2f%%) id=%s | "
                "止盈 %s (%+.2f%%) id=%s | 目标 %s",
                _res, sym, direction.upper(), entry, sl_price,
                sl_delta, sl_id,
                f"{tp_price:.6g}" if tp_price else "无", tp_pct, tp_id or "-",
                tp_all or "-")
            self._alert(
                f"🔄 保护单已更新（{_res}）{sym} {direction.upper()}\n"
                f"   止损 {sl_price:.8g} ({sl_pct:+.2f}%) id={sl_id}\n"
                f"   止盈 {f'{tp_price:.8g}' if tp_price else '无'} ({tp_pct:+.2f}%)"
                f"{' [未挂上]' if tp_err else ''} id={tp_id or '-'}"
            )
            if tp_err:
                # 2026-12-07：-4509（GTE TIF 不支持 closePosition TP）是
                # 业务性拒单，重试同样会失败。别再误导用户「巡检会重试补挂」。
                _perm = (('-4509' in tp_err) or ('-4116' in tp_err))
                _hint = ("该币止盈单被币安拒绝（TIF/持仓方向不支持），巡检重试"
                         "也会失败；仓位仍有止损保护，止盈需人工处理"
                         if _perm else
                         "仓位仍有止损保护，巡检会重试补挂止盈")
                self._critical(f"⚠️ {sym} 止盈未挂上（止损已生效）\n   {tp_err}\n"
                               f"   {_hint}",
                               key=f"amend_tp_{sym}")
                return OrderResult(False, sym, direction, abs(p["amount"]), p["mark"],
                                   sl_order_id=sl_id,
                                   error=f"止盈挂单失败: {tp_err}")
            return OrderResult(True, sym, direction, abs(p["amount"]), p["mark"],
                               sl_order_id=sl_id, tp_order_id=tp_id)

        except Exception as e:
            self._critical(f"❌ 改单失败 {sym}: {e}", key=f"amend_{sym}")
            return OrderResult(False, sym, "", error=str(e))

    # ------------------------------------------------------------------
    def close(self, symbol: str, reason: str = "manual") -> OrderResult:
        sym = symbol.upper()
        try:
            positions = self.c.get_positions(sym)
            # dry-run 下真实持仓可能为空，回退到虚拟持仓
            if not positions and self.dry_run:
                positions = [p for p in self.dry.all() if p.get("symbol") == sym]
            if not positions:
                try:
                    self.c.cancel_all(sym)
                except Exception:
                    pass
                # 无持仓可能是「交易所止盈/止损单刚平掉」，此时离场信号比巡检先到。
                # 以前直接删 pending → 这笔盈亏永远不会被巡检用 income 补记 →
                # 连亏/日亏熔断漏触发。保留 pending 交给巡检补记后清理。
                had = self.pending.get(sym) is not None
                if had:
                    log.info("%s 离场时已无持仓，保留 pending 交巡检补记盈亏", sym)
                else:
                    self.pending.remove(sym)
                return OrderResult(False, sym, "", error="无持仓")
            if len(positions) > 1:
                return OrderResult(
                    False, sym, "",
                    error=f"{sym} 检测到 {len(positions)} 个持仓（双向持仓模式），"
                          f"本程序只支持单向持仓，请先在币安切换为单向")

            p = positions[0]
            close_side = "SELL" if p["side"] == "LONG" else "BUY"

            if self.dry_run:
                self._alert(f"[DRY-RUN] 平仓 {sym} {p['side']} {abs(p['amount'])} ({reason})")
                self.pending.remove(sym)
                self.dry.remove(sym)
                return OrderResult(True, sym, p["side"].lower(), abs(p["amount"]),
                                   p["mark"], dry_run=True)

            # 平仓前先记权益，平仓后用差额算真实盈亏（含手续费和滑点）
            # 必须 fresh：缓存里的权益可能是 1.5 秒前的，算出来的盈亏会偏
            try:
                bal_before = self.c.get_balance(fresh=True)["total"]
            except Exception:
                bal_before = None

            # 撤保护单失败不能阻止平仓：用户要的是平掉仓位，
            # 撤单失败最多留个孤儿条件单，平仓后它会因无仓位而失效
            try:
                self.c.cancel_all(sym)
            except Exception as e:
                log.warning("%s 平仓前撤单失败（继续平仓）: %s", sym, e)
            seed = Signal(symbol=sym, direction="close", entry=None,
                          signal_id=f"{reason}-{int(time.time())}")
            close_order = self.c.market_order(sym, close_side, abs(p["amount"]),
                                              _coid("CL", seed), reduce_only=True)

            # 平仓单也可能 0 成交：不确认就删 pending 会留下裸奔的仓位
            if _num(close_order.get("executedQty")) <= 0:
                log.error("%s 平仓单未成交 executedQty=%r，仓位仍在",
                          sym, close_order.get("executedQty"))
                self._critical(f"❌ {sym} 平仓单未成交，仓位仍在，请手动处理",
                               key=f"close_{sym}")
                return OrderResult(False, sym, p["side"].lower(),
                                   error="平仓单未成交（executedQty=0）")

            fill_px = _num(close_order.get("avgPrice")) or p["mark"]

            # 再确认仓位真的清零：部分成交会残留，此时不能删 pending
            left = None
            for _ in range(3):
                try:
                    # 必须强制刷新：缓存里的持仓是平仓前的，会误判「没平掉」
                    poss = self.c.get_positions(sym, fresh=True)
                    left = abs(float(poss[0]["amount"])) if poss else 0.0
                except Exception:
                    left = None
                    break
                if left < 1e-9:
                    break
                time.sleep(0.3)

            if left is None:
                # 注意：返回空持仓（left=0）是平仓成功，不会走到这里。
                # 只有持仓查询接口本身报错（网络/币安异常）才是 None —— 此时
                # 平仓单已经成交，但没法确认仓位是否真的清零，保留 pending 并告警。
                self._critical(f"⚠️ {sym} 平仓单已成交，但持仓查询接口报错，"
                               f"无法确认是否清零（已保留 pending）\n"
                               f"   请手动确认：python main.py positions",
                               key=f"close_verify_{sym}")
                return OrderResult(False, sym, p["side"].lower(),
                                   error="平仓后持仓查询失败（不是无持仓）")

            if left > 1e-9:
                log.error("%s 平仓后仍剩 %.6g（部分成交），保留 pending 记录", sym, left)
                self._critical(f"⚠️ {sym} 平仓后仍剩 {left:.6g}，未完全平掉\n"
                               f"   请手动处理：python main.py close --symbol {sym}",
                               key=f"close_left_{sym}")
                return OrderResult(False, sym, p["side"].lower(),
                                   error=f"平仓未完全成交，剩余 {left:.6g}")

            bal = self.c.get_balance()
            # 2026-12-08：主动平仓也是余额跨档事件。以前只有开仓调
            # _check_balance，平仓后跨档永不提醒（+2000u 提利提醒失效）。
            try:
                self._check_balance(f"平仓 {sym}", bal["total"])
            except Exception:
                pass
            if bal_before is not None:
                pnl = bal["total"] - bal_before
            else:
                pnl = p["unrealized"]
            # 2026-11-29：用开仓时间作幂等 key，避免与巡检补记重复记账
            # 2026-12-01：p 来自 get_positions()，没有 created_at 字段；
            # 必须从 pending 取开仓时间作 key，否则永远退化成 sym，
            # 同一币第二次开仓的盈亏会被误判重复而漏记（连亏/日亏熔断失效）。
            _pinfo = self.pending.get(sym) or {}
            _key = str(_pinfo.get("created_at") or sym)
            # 2026-12-11：频道发过成本损信号的仓位，平仓盈亏照记，
            # 但不计入连亏（用户口径：成本损不算亏损）
            self.risk.record_trade_once(
                _key, pnl, bal["total"],
                count_as_loss=not bool(_pinfo.get("cost_exit")))
            self.pending.remove(sym)
            # 2026-12-09：仓位结束，清除「撤单未确认」告警去重标记，
            # 下次同币开仓再遇撤单失败能正常告警（否则永久沉默）。
            self._cancel_unconfirmed_warned.discard(sym)
            # 结构化单行日志
            log.info(
                "平仓成交 | %s %s | 数量 %s | 成交价 %.6g | 入场 %.6g | 盈亏 %+.2fU | "
                "原因 %s | 订单 %s | 权益 %.2fU | %s",
                sym, p["side"], abs(p["amount"]), fill_px, p["entry"], pnl,
                reason, close_order.get("orderId"), bal["total"],
                f"{(pnl/(bal['total']-pnl)*100):+.2f}%" if bal["total"] - pnl > 0 else "-")
            self._alert(
                f"🔵 平仓 {sym} {p['side']} {abs(p['amount'])} @ {fill_px:.6g}\n"
                f"   入场 {p['entry']:.6g} | 盈亏 {pnl:+.2f}U | 原因 {reason}\n"
                f"   订单 {close_order.get('orderId')} | 权益 {bal['total']:.2f}U\n"
                f"   {self.risk.summary()}"
            )
            self._notify_close(sym, p["side"], pnl, reason, bal["total"],
                               entry=p["entry"], fill_px=fill_px)
            # 平仓后余额可能跨档，检查一次
            if self.balance_watcher:
                try:
                    self.balance_watcher.check(bal["total"], f"平仓 {sym} 盈亏 {pnl:+.2f}U")
                except Exception as e:
                    log.warning("余额检查失败: %s", e)
            return OrderResult(True, sym, p["side"].lower(), abs(p["amount"]), p["mark"])

        except Exception as e:
            # 平仓抛异常时仓位可能还在，必须邮件告警，不能只记日志。
            # key 用 close_exc_ 与「平仓后查询失败 close_verify_」「剩余仓位 close_left_」
            # 区分：以前三处共用 close_{sym}，60 秒限流会把更严重的异常吞掉。
            self._critical(f"❌ 平仓异常 {sym}: {e}\n   仓位可能仍在，请手动检查",
                           key=f"close_exc_{sym}")
            return OrderResult(False, sym, "", error=str(e))

    # ------------------------------------------------------------------
    def pending_report(self, stale_minutes: int = 10) -> str:
        data = self.pending.all()
        if not data:
            return "没有待更新的仓位"
        stale = set(self.pending.stale(stale_minutes))
        lines = [f"待更新保护单的仓位：{len(data)} 个"]
        for sym, info in data.items():
            flag = f"  ⚠️ 超过 {stale_minutes} 分钟未更新" if sym in stale else ""
            if info.get("status") == "working":
                # 限价挂单还没成交：显示挂单价而不是 entry/兜底（都为空）
                lines.append(
                    f"  {sym} {info.get('direction','').upper()} "
                    f"📌限价挂单待成交 price={info.get('limit_price')}"
                    f"（超时自动撤）")
                continue
            lines.append(
                f"  {sym} {info.get('direction','').upper()} "
                f"entry={info.get('entry')} "
                f"兜底SL={info.get('provisional_sl')} 兜底TP={info.get('provisional_tp')}{flag}"
            )
        return "\n".join(lines)
