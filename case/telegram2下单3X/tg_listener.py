"""
Telegram 频道监听

用 Telethon（用户账号 MTProto）而不是 Bot API —— 因为 Bot API 只能收到
「bot 自己加入的群」的消息，公开频道加不进去。

首次运行会要求输入手机验证码，登录后 session 文件会保存，之后免登录。

依赖：pip install telethon
需要：https://my.telegram.org 申请 api_id / api_hash
"""
import asyncio
import inspect
import logging
import os
import time
from typing import Awaitable, Callable, Dict, Optional

import signal_parser as sp

log = logging.getLogger(__name__)

try:
    from telethon import TelegramClient, events
    from telethon.errors import SessionPasswordNeededError
    HAS_TELETHON = True
except ImportError:
    HAS_TELETHON = False
    TelegramClient = None


class SessionInvalidError(RuntimeError):
    """Telegram 登录态被服务端作废（session 不能再用了，必须重新登录）"""


# Telethon 不同版本类名略有差异，按类名判断最稳
_DEAD_SESSION_ERRORS = {
    "AuthKeyDuplicatedError", "AuthKeyUnregisteredError", "AuthKeyInvalidError",
    "SessionRevokedError", "SessionExpiredError",
}


def is_dead_session(exc: BaseException) -> bool:
    return type(exc).__name__ in _DEAD_SESSION_ERRORS


def session_invalid_hint(session_path: str) -> str:
    name = session_path if session_path.endswith(".session") else session_path + ".session"
    return (
        "Telegram 登录态已被服务端作废，程序收不到消息、也不会下单。\n"
        "原因：同一份 session 文件在两个不同 IP 上同时使用过\n"
        "（常见：两台机器共用同一个 .session，或代理节点切换导致出口 IP 变化）。\n"
        "修复步骤：\n"
        "  1) 停掉所有正在运行本程序的机器/进程（同一 session 只能一个进程用）\n"
        f"  2) 旧文件 {name} 已永久失效，先改名成 {name}.bak\n"
        "  3) 在运行机上执行：python tg_login.py\n"
        "     按提示输入手机号 → Telegram 验证码 → 两步验证密码（如有）\n"
        "  4) 重新启动 trader.py；只在一台机器跑，代理节点固定不要自动切换"
    )


def resolve_channel(ch):
    """频道标识归一化

    @username / t.me/xxx  → 原样返回字符串
    -1001234567890        → 转成 int（Telethon 只认 int 形式的频道 ID）
    """
    s = str(ch).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    return s


def build_proxy(proxy_url: str):
    """把 http://127.0.0.1:7897 转成 Telethon 需要的 proxy 参数

    支持 http / socks5，留空返回 None（直连）
    """
    if not proxy_url or not proxy_url.strip():
        return None
    from urllib.parse import urlparse
    raw = proxy_url.strip()
    # 2026-12-03：用户常写「127.0.0.1:7897」漏 scheme，urlparse 会把
    # 127.0.0.1 当 scheme、hostname 为空 → 旧版静默返回 None（直连），
    # 国内直连不上 TG 且没有任何告警。补默认 scheme 后再解析。
    if "://" not in raw:
        raw = "http://" + raw
    u = urlparse(raw)
    if not u.hostname:
        log.error("TG 代理配置无效：%s（无法解析主机名），请写成 "
                  "http://127.0.0.1:7897 或 socks5://...；本进程将直连",
                  proxy_url)
        return None
    scheme = (u.scheme or "http").lower()
    # socks5h/socks4a 统一成 python-socks 认的名字
    if scheme.startswith("socks5"):
        scheme = "socks5"
    elif scheme.startswith("socks4"):
        scheme = "socks4"
    elif scheme not in ("http", "https"):
        log.error("TG 代理协议不支持：%s（仅 http/socks5），将直连", scheme)
        return None
    if u.port is None:
        log.warning("TG 代理 %s 未写端口，默认用 7897", proxy_url)
    ret = {
        "proxy_type": scheme,
        "addr": u.hostname,
        "port": u.port or 7897,
    }
    # 2026-12-03：带账号密码的代理以前直接丢弃 → 认证必失败、TG 连不上。
    if u.username:
        ret["username"] = u.username
        ret["password"] = u.password or ""
    return ret


class TgListener:
    async def _extract_reply_ctx(self, message):
        """2026-12-10：提取 Telegram 引用/回复消息的上下文（只观测，不参与下单）。

        Telethon 1.45 的 Message.reply_to 是 MessageReplyHeader：
          - reply_to_msg_id：被引用消息ID → 可 get_messages 取原文
          - quote_text：Telegram 新版「引用片段」文字，事件里直接带
        返回 dict 或 None。取原文失败不影响主流程（引用仍是空的，退化为现有猜测逻辑）。
        """
        rt = getattr(message, "reply_to", None)
        if not rt:
            return None
        ctx = {
            "reply_to_id": getattr(rt, "reply_to_msg_id", None),
            "quote_text": (getattr(rt, "quote_text", None) or "").strip(),
            "ref_text": "",
        }
        # 尝试取被引用消息原文（TG 请求，不消耗币安权重）
        rid = ctx["reply_to_id"]
        if rid and self.client is not None:
            try:
                ref = await self.client.get_messages(self._entity, ids=rid)
                if ref and getattr(ref, "message", None):
                    ctx["ref_text"] = ref.message.strip()
            except Exception as e:
                log.debug("取引用消息 #%s 原文失败: %s", rid, e)
        return ctx

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        phone: str,
        channel: str,
        session_path: str = "tg_session",
        dedup_file: str = "state/seen_msgs.json",
        proxy_url: str = "",
    ):
        if not HAS_TELETHON:
            raise RuntimeError(
                "缺少 telethon，请先执行：pip install telethon")
        self.api_id = api_id
        self.api_hash = api_hash
        self.phone = phone
        self.channel = channel
        self.session_path = session_path
        self.proxy_url = proxy_url
        self.client: Optional[TelegramClient] = None
        self._seen = self._load_seen(dedup_file)
        self._seen_file = dedup_file
        # 记录每个消息最后处理过的文本，用来识别「假编辑」：
        # 点赞、表情回应、回复计数变化都会触发 MessageEdited，但正文没变
        self._last_text: Dict[int, str] = {}
        # 2026-12-14：告警出口。旧版代码里直接写 self.ex._critical(...) /
        # getattr(self, "notifier")，但两个属性从来没被赋值 →
        # FloodWait 告警和「频道撤回消息」提醒全部静默丢失（只剩日志）。
        # 由 run_live 构造后注入。
        self.ex = None
        self.notifier = None

    # ---------------- 去重 ----------------
    def _load_seen(self, path):
        import json, os
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return set(json.load(f))
            except Exception as e:
                # 2026-12-14：损坏必须留痕。旧版静默吞掉 → 去重集合清零，
                # 而 TG 断线重连会补发停机期间的消息；10 分钟内的开仓信号
                # 会被当成新的再执行一次（同币已有仓会被 open() 拦住，
                # 但 TPSL/离场仍会重复处理）。至少让人知道去重失效了。
                log.error("❌ 去重记录损坏（%s），本次去重集合为空，"
                          "可能重复处理最近 10 分钟内的补发消息: %s", path, e)
                try:
                    os.replace(path, path + ".corrupt")
                except Exception:
                    pass
        return set()

    def _save_seen(self):
        import json, os
        d = os.path.dirname(self._seen_file)
        if d:
            os.makedirs(d, exist_ok=True)
        # 2026-12-03：set 无序，list(set)[-5000:] 截到的是「任意 5000 条」，
        # 实测 6 万条时最新 5000 条一条不剩 → 重启后补发的最新消息被当新信号
        # 重复下单。改为按 id 升序近似「最新」（TG msg_id 单调递增）。
        recent = sorted(self._seen)[-5000:]
        # 原子写：崩溃时不会留下半个 json 导致重启后去重记录全丢
        tmp = self._seen_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(recent, f)
        os.replace(tmp, self._seen_file)

    # ---------------- 主循环 ----------------
    async def run(self, on_message: Callable[[str, int], Awaitable[None]]):
        """on_message(text, msg_id) 收到新消息时调用"""
        proxy = build_proxy(self.proxy_url)
        if proxy:
            log.info("使用代理 %s:%s (%s)", proxy["addr"], proxy["port"], proxy["proxy_type"])
        self.client = TelegramClient(
            self.session_path, self.api_id, self.api_hash,
            proxy=proxy,
            connection_retries=5,
            retry_delay=3,
            timeout=20,
        )

        log.info("连接 Telegram...")
        try:
            await self.client.connect()
            if await self.client.is_user_authorized():
                log.info("session 有效，无需验证码")
            else:
                if not self.phone:
                    raise RuntimeError(
                        "session 未授权，且没配 TG_PHONE，无法登录。\n"
                        f"  1) 确认 {self.session_path}.session 在当前目录"
                        f"（当前工作目录：{os.getcwd()}）\n"
                        "  2) 或在 .env.bot 里填 TG_PHONE=+86... 后重新运行"
                        "（会要求输一次验证码）")
                log.info("session 无效，用手机号重新登录...")
                await self.client.start(phone=self.phone)
        except SessionPasswordNeededError:
            log.error("账号开启了两步验证，请在终端手动输入密码")
            raise
        except Exception as e:
            if is_dead_session(e):
                raise SessionInvalidError(session_invalid_hint(self.session_path)) from e
            raise

        try:
            me = await self.client.get_me()
        except Exception as e:
            if is_dead_session(e):
                raise SessionInvalidError(session_invalid_hint(self.session_path)) from e
            raise
        log.info("已登录：%s (@%s)", me.first_name, me.username or "-")

        # session 文件等价于账号登录态，权限收紧到 600（Windows 上无效，忽略）
        try:
            import os
            sess = self.session_path
            if not sess.endswith(".session"):
                sess += ".session"
            if os.path.exists(sess):
                os.chmod(sess, 0o600)
        except Exception:
            pass

        # 解析频道
        target = resolve_channel(self.channel)
        try:
            entity = await self.client.get_entity(target)
            # 2026-12-10：保存实体，供 _extract_reply_ctx 取被引用消息原文
            self._entity = entity
        except Exception as e:
            log.error("找不到频道 %s: %s", target, e)
            raise
        title = getattr(entity, "title", target)
        log.info("开始监听：%s", title)

        # 回调是否接受 msg_dt（消息发出时间）：用来拦住断线补发的旧信号。
        # 用签名探测而不是 try/except TypeError —— 后者会把回调内部的 TypeError
        # 也当成「签名不兼容」，接着再调一次 → 同一条信号被处理两遍。
        try:
            _params = inspect.signature(on_message).parameters
            _accepts_dt = "msg_dt" in _params
            # 2026-12-10：reply_ctx 是可选观测参数，老回调（回放/测试）没有也能跑
            _accepts_reply = "reply_ctx" in _params
        except (TypeError, ValueError):
            _accepts_dt = False

        @self.client.on(events.NewMessage(chats=entity))
        async def _handler(event):
            text = (event.message.message or "").strip()
            msg_id = event.message.id
            if not text:
                return
            # 2026-11-30：收到消息就打一行，排查「频道发了但 bot 没反应」。
            # 以前这里是静默的，无法区分「没收到」和「收到但被去重挡了」。
            log.info("📩 TG 收到消息 #%d：%s", msg_id,
                     text.replace("\n", " ")[:80])
            # 2026-12-10：提取 Telegram 引用/回复消息的上下文（引用优先归属）。
            # 【必须定义 _reply_ctx】——传参处会用它，漏定义会让每条消息
            # 都抛 NameError、信号全丢（2026-12-10 实盘事故）。
            _reply_ctx = None
            try:
                _reply_ctx = await self._extract_reply_ctx(event.message)
            except Exception as e:
                log.debug("提取引用上下文失败: %s", e)
            if _reply_ctx:
                log.info("🔗 消息 #%d 带引用：引用ID=%s | 引用文字=%r | 原文=%r",
                         msg_id, _reply_ctx.get("reply_to_id"),
                         (_reply_ctx.get("quote_text") or "")[:60],
                         (_reply_ctx.get("ref_text") or "")[:80])
            # 2026-12-03：把「最后收到 TG 消息的时间」报给健康检查。
            # 心跳以前只在 housekeeping 打（它不依赖 TG），TG 断线时健康检查
            # 照样 ok，外部监控发现不了「进程活着但收不到信号」。
            try:
                import health as _h
                # 2026-12-14：必须用 set_extra（不刷新心跳）——旧版用 beat()，
                # 主循环已卡死时来一条 TG 消息就把 last_beat 刷新，
                # /health 假活返回 200，外部监控发现不了 bot 卡死。
                _h.set_extra(tg_last_seen=int(time.time()))
            except Exception:
                pass
            if msg_id in self._seen:
                log.info("   └ #%d 已在去重记录中，跳过（重复/重启补发）", msg_id)
                return
            # 2026-12-06：seen 必须在回调【成功】后才写。旧版先写再调，
            # 回调一旦抛异常（网络抖动/解析bug/临时错误），这条消息永久
            # 被当「已处理」→ 信号永久漏单。成功后写若遇进程崩溃，重启
            # 重放一条，由 30 秒开仓冷却兜住，代价远小于漏单。
            self._last_text[msg_id] = text
            # 长期运行防内存膨胀：超过 1 万条只留最近 5000
            if len(self._last_text) > 10000:
                keep = list(self._last_text)[-5000:]
                self._last_text = {k: self._last_text[k] for k in keep}
            _ok = False
            try:
                if _accepts_dt:
                    if _accepts_reply:
                        await on_message(text, msg_id, msg_dt=event.message.date,
                                         reply_ctx=_reply_ctx)
                    else:
                        await on_message(text, msg_id, msg_dt=event.message.date)
                else:
                    await on_message(text, msg_id)
                _ok = True
            except Exception as e:
                log.exception("处理消息异常: %s", e)
            if _ok:
                self._seen.add(msg_id)
            # 每条立即落盘（成功/失败都写，保证 _last_text 不丢）：
            # 一天几十条消息，IO 可忽略。
            self._save_seen()

        # 频道经常编辑消息修正止盈止损，不监听的话会一直用错的价位
        @self.client.on(events.MessageEdited(chats=entity))
        async def _edited(event):
            msg_id = event.message.id
            text = (event.message.message or "").strip()
            if not text:
                return
            # 点赞/表情回应/回复计数变化也会触发 MessageEdited，但正文没变。
            # 这类事件必须忽略：否则每条被点赞的旧信号都会重新解析一遍，
            # 白白消耗币安 API 权重（418 的元凶之一）
            if self._last_text.get(msg_id) == text:
                log.debug("消息 #%d 触发编辑事件但正文未变（点赞/表情/回复），忽略", msg_id)
                return
            self._last_text[msg_id] = text

            # 正文真的变了：交给 trader 判断。
            # 开仓信号交给 trader 判断「同向 → 忽略防重复 / 反向 → 反手」，
            # 不能在这里一刀切丢弃，否则频道真改了方向就漏单
            ev = sp.parse(text)
            log.info("消息 #%d 正文变更（%s），重新解析", msg_id, ev.kind)
            try:
                # 同样按签名探测决定是否传 msg_dt：不能用 try/except TypeError 兜底，
                # 那会把回调内部的 TypeError 当成签名问题再跑一遍 → 重复下单
                if _accepts_dt:
                    await on_message(text, msg_id, from_edit=True,
                                     # 2026-12-07：编辑消息是「现在」的指令，
                                     # 用 edit_date 算时效；原始 date 会让
                                     # 1 小时后的修正被 max_signal_age 拦掉。
                                     msg_dt=(getattr(event.message, "edit_date", None)
                                             or event.message.date))
                else:
                    await on_message(text, msg_id, from_edit=True)
            except Exception as e:
                log.exception("处理编辑消息异常: %s", e)

        @self.client.on(events.MessageDeleted(chats=entity))
        async def _deleted(event):
            # 2026-12-03：频道撤回消息（尤其是刚发的开仓信号）以前完全无处理，
            # bot 已开的仓会一直留着。但「删除」不等于「平仓指令」——可能是
            # 发错重复单、平台删广告，贸然市价平仓风险更大。
            # 折中：只告警提醒人工核对，不自动平仓。
            for _id in (event.deleted_ids or []):
                _prev = self._last_text.get(_id)
                if not _prev:
                    continue
                _ev = sp.parse(_prev)
                if _ev.kind in (sp.OPEN, sp.CLOSE, sp.TPSL, sp.TP_HIT,
                                sp.BREAKEVEN, sp.PROFIT_MOVE):
                    log.warning("频道撤回了消息 #%d（原为 %s %s），"
                                "如已按此信号下单请人工核对仓位",
                                _id, _ev.kind, _ev.symbol or "-")
                    # 2026-12-14：撤回的是开仓/离场信号，属重大变动，
                    # 必须走 _critical 发邮件（TG 可能没配）。旧版只找
                    # self.notifier（从未赋值）→ 这条提醒从来没发出去过。
                    try:
                        if getattr(self, "ex", None) is not None:
                            self.ex._critical(
                                f"⚠️ 频道撤回了消息 #{_id}"
                                f"（原为 {_ev.kind} {_ev.symbol or '-'}）\n"
                                f"   如已按这条信号下过单，请人工核对仓位",
                                key=f"msg_deleted_{_id}")
                        elif getattr(self, "notifier", None):
                            self.notifier.send(
                                f"⚠️ 频道撤回消息 #{_id}（原 {_ev.kind} "
                                f"{_ev.symbol or '-'}），请核对是否有对应仓位")
                    except Exception:
                        pass
                self._last_text.pop(_id, None)

        log.info("监听已启动，等待消息...（Ctrl+C 退出）")
        try:
            await self.client.run_until_disconnected()
        except Exception as e:
            # AuthKeyDuplicated：Telegram 认为同一 session 在两个 IP 上使用，
            # 直接把 auth key 作废。旧 session 永久失效，只能重新登录。
            if is_dead_session(e):
                raise SessionInvalidError(session_invalid_hint(self.session_path)) from e
            # 2026-12-14：FloodWait（TG 限频）单独处理。
            # 旧版只打日志然后 raise → SystemExit(3) → systemd 每 5 秒重启一次，
            # 而限频期间每次重连都会再撞一次 FloodWait，50 次后 StartLimitBurst
            # 打满、服务直接 failed，bot 彻底停摆，还看不出是限频。
            # 现在先在进程内睡够限频时长再退出，让下一次启动就能连上。
            _cname = type(e).__name__
            if "Flood" in _cname:
                try:
                    _secs = int(getattr(e, "seconds", 60) or 60)
                except Exception:
                    _secs = 60
                _wait = max(5, min(_secs + 5, 900))
                log.error("⏳ Telegram FloodWait %d 秒（限频）：先等 %d 秒再退出重连，"
                          "避免 5 秒重启循环反复撞限频", _secs, _wait)
                if getattr(self, "ex", None) is not None:
                    try:
                        self.ex._critical(
                            f"⏳ TG 频道限频 FloodWait {_secs} 秒\n"
                            f"   bot 会先等待 {_wait} 秒再自动重连，这段时间收不到信号\n"
                            f"   若频繁出现：检查是否同一 session 在多处登录",
                            key="tg_flood")
                    except Exception:
                        pass
                await asyncio.sleep(_wait)
            raise
        finally:
            self._save_seen()
            log.info("去重记录已保存，共 %d 条", len(self._seen))

    async def stop(self):
        if self.client:
            await self.client.disconnect()


def check_ready(api_id, api_hash, channel) -> str:
    """部署前自检，返回问题描述，空字符串表示 OK"""
    if not HAS_TELETHON:
        return "未安装 telethon：pip install telethon"
    if not api_id or not api_hash:
        return "缺少 api_id / api_hash（去 https://my.telegram.org 申请）"
    if not channel:
        return "缺少 TG_CHANNEL（频道 @用户名 或 链接）"
    return ""
