# -*- coding: utf-8 -*-
"""实盘下单入口（主网 2X 满仓滚仓，对齐回测口径）。

命令
----
    python trade.py status                 # 看策略应有状态 + 交易所实际持仓
    python trade.py sync_state             # 跟随 step() 状态机（回测口径：8ATR止损+60h冷却+趋势失效）
    python trade.py sync                   # 仅按 4h EMA 方向对齐（旧口径，无止损）
    python trade.py open long 150          # 手动开多，名义 150U
    python trade.py close                  # 手动全平

安全
----
* 主网 key 只从 exchange.key_file 指向的受保护文件读，不进 config/git。
* exchange.enabled=False 时任何下单命令都会被拒绝。
* sync_state 幂等：先跑 live_monitor.step() 推进状态机，再让真实持仓 + 8ATR 止损单
  完全跟随 state['mode'] / state['stop_price']；名义=真实可用余额×杠杆×0.97（满仓滚仓）。
"""

import argparse
import datetime
import json
import os
import sys
import time

import live_monitor as L
from exchange import BinanceError, BinanceFutures

LOG_PATH = os.path.join(L.HERE, "trade.log")
LOCK_PATH = os.path.join(L.HERE, ".order.lock")
# [坑66] 脚本自己开出的真实仓建档：用来做账实核对，脚本只管自己开的仓，
# 绝不接管/挂止损/平掉用户手动开或改过的仓。独立文件，不进 state.json / git。
POS_FILE = os.path.join(L.HERE, "script_position.json")


def load_script_pos():
    try:
        with open(POS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:                                # noqa: BLE001
        return {}


def save_script_pos(rec):
    try:
        tmp = POS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False)
        os.replace(tmp, POS_FILE)
    except Exception as err:                         # noqa: BLE001
        log(f"[警告] 保存脚本持仓建档失败：{err}")


def clear_script_pos():
    try:
        os.remove(POS_FILE)
    except OSError:
        pass


def _pos_matches(rec, pos):
    """真实持仓与脚本建档是否一致（方向相同 + 数量容差 1%）。"""
    try:
        return (rec.get("side") == pos["side"]
                and abs(float(rec.get("qty", 0)) - pos["qty"])
                <= max(1e-6, pos["qty"] * 0.01))
    except Exception:                                # noqa: BLE001
        return False


def cfg_bool(v, default=False, name="配置"):
    """严格解析布尔配置。

    [坑50] `bool("false")` 是 True —— 配置写成字符串 "false" 时，
    `not enabled` 检查会通过仍照常下单；`allow_mainnet="false"` 更会误连主网。
    只认真 bool / 0,1 / true,false,yes,no,on,off；无法识别的直接报错，不猜。
    """
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
    raise ValueError(f"{name} 布尔值无法识别：{v!r}（JSON 里请写 true/false，不要加引号）")


class OrderLock:
    """跨进程下单互斥锁（Windows / Linux 通用，纯标准库）。

    [坑47] cron 每分钟/每小时触发，用户又可能同时手动执行 trade.py。
    两边都查到「空仓」→ 各开一单 = 双开仓位。
    用 O_CREAT|O_EXCL 建排他锁文件实现互斥；TTL 兜住进程崩溃后的残留锁。
    """

    LOCK_TTL = 600          # 10 分钟；正常下单远小于此

    def __init__(self, path=None):
        self.path = path or LOCK_PATH
        self.held = False

    def _clear_stale(self):
        try:
            if os.path.exists(self.path) and \
                    time.time() - os.path.getmtime(self.path) > self.LOCK_TTL:
                os.remove(self.path)
        except OSError:
            pass

    def acquire(self):
        self._clear_stale()
        for attempt in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, f"pid={os.getpid()} at={time.time():.0f}\n".encode())
                finally:
                    os.close(fd)
                self.held = True
                return
            except FileExistsError:
                if attempt == 0:
                    time.sleep(1.0)
                    self._clear_stale()
                    continue
        raise RuntimeError(
            "另一个下单进程正在运行（或残留 .order.lock），本次跳过以避免双开。"
            "确认无其他进程后可删除 live/.order.lock")

    def release(self):
        if self.held:
            try:
                os.remove(self.path)
            except OSError:
                pass
            self.held = False


def log(msg, console=True):
    """写订单日志：文件必写，控制台按需显示。

    [坑31] 时间戳固定用 UTC+8，与邮件、monitor.log 保持一致；
    Linux 服务器是 UTC 时也不会出现"日志时间比邮件时间差 8 小时"。
    """
    line = f"[{datetime.datetime.now(L.CST):%Y-%m-%d %H:%M:%S}] {msg}"
    if console:
        print(line, flush=True)
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 2 * 1024 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:                                # noqa: BLE001
        pass


def load_key_file(path):
    """从受保护凭据文件读取 BINANCE_API_KEY / BINANCE_API_SECRET（不进 config/git）。"""
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def build_client(cfg, allow_disabled=False):
    """创建交易所客户端。

    [坑41] `exchange.enabled=false` 只应拦住「下单」，不应拦住「查看」——
    否则用户想停下单确认仓位是否安全时，反而什么都看不到。
    status 命令传 allow_disabled=True。
    [主网版] 密钥优先从 exchange.key_file 指向的受保护文件读取，
    不写进 config.json、不进 git。
    """
    e = cfg.get("exchange") or {}
    enabled = cfg_bool(e.get("enabled"), default=False, name="exchange.enabled")
    if not enabled and not allow_disabled:
        sys.exit("[拒绝] config.json 里 exchange.enabled = false，下单已禁用"
                 "（查看持仓可用 trade.py status）")
    key, secret = e.get("api_key"), e.get("api_secret")
    kf = e.get("key_file")
    if kf:
        try:
            kv = load_key_file(kf)
            key = kv.get("BINANCE_API_KEY") or key
            secret = kv.get("BINANCE_API_SECRET") or secret
        except Exception as err:
            sys.exit(f"[拒绝] 读取凭据文件 {kf} 失败：{err}")
    if not key or not secret:
        sys.exit("[拒绝] 未找到 API key/secret（既不在 config 也不在 key_file）")

    testnet = cfg_bool(e.get("testnet"), default=True, name="exchange.testnet")
    allow_mainnet = cfg_bool(e.get("allow_mainnet"), default=False,
                             name="exchange.allow_mainnet")
    ex = BinanceFutures(
        key, secret,
        testnet=testnet,
        allow_mainnet=allow_mainnet,
        log_file=LOG_PATH,
    )
    ex.min_interval = float(e.get("min_interval_sec", 1.0))
    return ex, e


def _fmt_pos(p):
    if p["side"] == "flat":
        return "空仓"
    return f"{p['side']} {p['qty']} @ {p['entry']:,.2f}（{p['leverage']}x, {p['margin_type']}）"


def cmd_status(ex, e, cfg):
    symbol = cfg.get("symbol", "BTCUSDT")
    print("=== 策略侧 ===")
    try:
        snap = L.snapshot(cfg)
        print(f"  当前价      {snap['price']:,.2f}")
        print(f"  4h EMA50/200 {snap['ema_fast']:,.0f} / {snap['ema_slow']:,.0f}")
        print(f"  应有状态    {snap['want']}")
        st = L.load_state()
        cd = int(st.get("cooldown_until", 0) or 0)
        now_ms = int(time.time() * 1000)
        if now_ms < cd:
            print(f"  冷却中      还剩 {(cd - now_ms) / 3600000:.1f} 小时")
        else:
            print("  冷却        无")
        flag = os.path.exists(os.path.join(L.HERE, "STOP.flag"))
        print(f"  停用开关    {'STOP.flag 存在（已停用，sync 会被拒绝）' if flag else '无'}")
    except Exception as ex_:
        print(f"  取行情失败：{ex_}")
    print("=== 交易所侧 ===")
    print(f"  网络        {'测试网' if ex.testnet else '⚠ 主网'}")
    print(f"  时间偏移    {ex._offset_ms:+d} ms")
    # [坑43] 交易所查询也要兜异常：限流时直接崩栈，用户看不到任何有用信息
    try:
        print(f"  持仓        {_fmt_pos(ex.position(symbol))}")
        b = ex.balance()
        print(f"  余额        {b['balance']:,.2f} USDT（可用 {b['available']:,.2f}）")
    except BinanceError as err:
        print(f"  查询失败    {err}")
        if err.code == -1003:
            print("              → IP 被限流，稍后再试或换网络（测试网对共享 IP 敏感）")


def cmd_sync(ex, e, cfg):
    symbol = cfg.get("symbol", "BTCUSDT")
    # [坑39] 杠杆在 config 里有两处：顶层 leverage（邮件/回测口径）和
    # exchange.leverage（下单口径）。只改一处会造成「邮件说 2x、实际下 3x」。
    top_lev = float(cfg.get("leverage", 2.0))
    lev = float(e.get("leverage", top_lev))
    if abs(lev - top_lev) > 1e-9:
        log(f"[警告] 杠杆配置不一致：config.leverage={top_lev:g}x，"
            f"exchange.leverage={lev:g}x —— 按下单段 {lev:g}x 执行")
    notional = float(e.get("notional_usdt", 150))
    margin_type = e.get("margin_type", "CROSSED")

    snap = L.snapshot(cfg)

    # [坑38] 行情新鲜度检查：数据源异常时可能返回陈旧 K 线，
    # 按几天前的信号下单 = 下错单。1h K 线正常在 1~2 小时内，
    # 超过 3 小时直接拒绝（宁可不下单）。
    bar_t = int(snap.get("bar_t") or 0)
    if bar_t:
        age_h = (time.time() * 1000 - bar_t) / 3600000
        if age_h > 3.0:
            sys.exit(f"[拒绝] 行情数据过旧：最后一根 K 线在 {age_h:.1f} 小时前，"
                     f"不下单。请检查网络或行情源")

    want = snap["want"]
    pos = ex.position(symbol)
    age_txt = (f" | K线距今 {(time.time() * 1000 - bar_t) / 3600000:.1f}h"
               if bar_t else "")
    log(f"信号 {want} | 交易所 {_fmt_pos(pos)} | 价格 {snap['price']:,.2f}{age_txt}")

    # [坑18] 停用开关：只拦「开新仓」，平仓永远放行——
    # 停用状态下更应该允许减仓，否则想退出都退不掉。
    stopped = os.path.exists(os.path.join(L.HERE, "STOP.flag"))

    if want == "flat":
        if pos["side"] == "flat":
            log("无需操作：已是空仓")
            return
        log(f"平仓：策略要求空仓（当前 {pos['side']} {pos['qty']}）")
        ex.close_position(symbol)
        log(f"完成：{_fmt_pos(ex.position(symbol))}")
        return

    if stopped:
        sys.exit("[拒绝] STOP.flag 存在（本机已停用），不开新仓。"
                 "如需平仓用 trade.py close；要恢复开仓请删除 live/STOP.flag")

    if pos["side"] == want:
        log(f"无需操作：已持{want}，与策略一致")
        return

    # [坑19] 冷却期只在「要开新仓」时生效（平仓不受限，否则止损失败会卡死）
    st = L.load_state()
    cd = int(st.get("cooldown_until", 0) or 0)
    now_ms = int(time.time() * 1000)
    if now_ms < cd:
        log(f"暂不开仓：策略冷却还剩 {(cd - now_ms) / 3600000:.1f} 小时"
            f"（强制开仓用 trade.py open {want}）")
        return

    if pos["side"] != "flat":
        log(f"反手：{pos['side']} → {want}，先平仓")
        ex.close_position(symbol)
        pos = ex.position(symbol)
        if pos["side"] != "flat":
            log("[警告] 平仓后仍有持仓，中止开仓以免反向叠加")
            return

    log(f"开{want}：名义 {notional}U / {lev:g}x")
    order = ex.open_position(symbol, want, notional, lev, margin_type=margin_type)
    log(f"完成：{_fmt_pos(ex.position(symbol))}  "
        f"成交 {order.get('executedQty')} @ {float(order.get('avgPrice') or 0):,.2f}")


def cmd_sync_state(ex, e, cfg):
    """仅在「信号变更」时让真实持仓 + 8×ATR 止损单跟随 step() 状态机（=回测口径）。

    [约定] 只在 step() 产生真实事件（ENTER 开仓 / STOP 止损 / TREND 趋势失效）
    时才动真实仓；无事件时本轮只推进状态机，绝不查仓、补仓、改仓或撤止损单。
    这样用户手动平仓 / 手动干预后，不会被脚本在下一轮自动补回满仓。

    回测 2410× 的完整逻辑（8×ATR 止损、60h 冷却、趋势失效、次根开盘成交）
    都在 step() 里，已由 verify.py 验证与引擎逐点一致。有事件时：
      1) 先跑 step(cfg) 推进状态机并落盘 state.json
      2) 读 state['mode'] 作为唯一目标方向，state['stop_price'] 作为止损价
      3) 真实持仓对齐目标；名义 = 真实可用余额 × 杠杆 × 0.97（满仓滚仓，留 3% 缓冲）
      4) 开仓后挂 STOP_MARKET 止损单；空仓/反手时撤旧止损单
    """
    symbol = cfg.get("symbol", "BTCUSDT")
    top_lev = float(cfg.get("leverage", 2.0))
    lev = float(e.get("leverage", top_lev))
    margin_type = e.get("margin_type", "CROSSED")
    sl_mult = float(cfg.get("stop_atr", 8.0))
    buf = float(e.get("notional_buffer", 0.97))

    # 1) 推进状态机（含止损判定、趋势失效、60h 冷却、次根开盘成交）
    s, snap, events = L.step(cfg)
    if snap is None:
        log("step() 本轮跳过（取数失败/预热未完成），不动真实持仓")
        return
    bar_t = int(snap.get("bar_t") or 0)
    if bar_t:
        age_h = (time.time() * 1000 - bar_t) / 3600000
        if age_h > 3.0:
            sys.exit(f"[拒绝] 行情过旧：最后一根 K 线在 {age_h:.1f} 小时前，不下单")

    # [约定·信号变更才下单] 无事件 = 无信号变更，本轮只推进状态机，绝不碰真实账户。
    # 这样用户手动平仓后不会被下一轮自动补回；止损单由交易所托管，也不依赖脚本校对。
    events = events or []
    if not events:
        log(f"无信号变更，不动真实仓：state={s.get('mode', 'flat')} "
            f"price={snap['price']:,.2f} events=[]")
        return

    target = s.get("mode", "flat")
    stop_px = float(s.get("stop_price") or 0.0)
    pos = ex.position(symbol)
    log(f"[信号变更] events={[x[0] for x in events]} | 状态机 target={target} "
        f"stop={stop_px:,.2f} | 交易所 {_fmt_pos(pos)} | price={snap['price']:,.2f}")

    # [坑66] 账实核对：脚本只认自己开出的仓，绝不碰用户手动开/改/平的仓。
    # 避免出现「状态机有信号 → 把用户手动仓当成自己的 → 挂止损/反手/平掉」= 06:13 重演。
    # 规则：
    #   - 真实有仓、建档却是空 → 这是用户手动仓，一律不接管，直接返回（连止损都不挂）
    #   - 真实有仓、与建档不符（方向/数量变了）→ 用户手动改过，一律不接管，直接返回
    #   - 真实与建档一致 → 确认是脚本的仓，才允许后续平仓/挂止损/反手
    #   - 真实空仓、建档非空 → 脚本仓已被手动平/止损平，清建档，本轮按空仓处理
    rec = load_script_pos()
    if pos["side"] != "flat":
        if not rec or not _pos_matches(rec, pos):
            log(f"[账实核对·拒绝接管] 真实持仓 {_fmt_pos(pos)} 不是脚本建档的仓"
                f"（建档={rec or '空'}）。判定为你手动开/改的仓，脚本不挂止损、"
                f"不平仓、不反手，仅报警。")
            return
    elif rec:
        log(f"[账实核对] 真实已空仓，清除脚本旧建档 {rec}；本轮不动，等下一轮信号")
        clear_script_pos()
        return

    stopped = os.path.exists(os.path.join(L.HERE, "STOP.flag"))

    # 2) 目标空仓 / 无持仓：平真实仓 + 撤止损单（平仓永不受 STOP.flag 拦）
    # [坑63] 必须「先平仓、后撤止损」：若先撤止损而平仓失败，持仓瞬间裸奔。
    # 止损单留到平仓完成后再撤，即便平仓途中触发止损也只是帮忙平掉，不会反开。
    if target == "flat":
        if pos["side"] != "flat":
            log(f"平仓：状态机要求空仓（当前 {pos['side']} {pos['qty']}）")
            ex.close_position(symbol)
            clear_script_pos()
            log(f"完成：{_fmt_pos(ex.position(symbol))}")
        else:
            log("无需操作：已是空仓")
        ex.cancel_stop_orders(symbol)
        return

    # 3) 已有同向持仓：只核对/补挂止损单，不调仓（回测持仓期间不 resize）
    if pos["side"] == target:
        if stop_px > 0:
            ex.place_stop_loss(symbol, target, stop_px)
        else:
            # [坑60] 持仓中状态机却没给止损价 = 数据异常，绝不留裸仓：撤掉旧单+平仓
            log("[高危] 持仓中状态机止损价缺失，撤止损单并平仓以防裸奔")
            ex.cancel_stop_orders(symbol)
            ex.close_position(symbol)
            clear_script_pos()
            log(f"已避险平仓：{_fmt_pos(ex.position(symbol))}")
            return
        log(f"无需调仓：已持{target}，与状态机一致，止损单已校对")
        return

    # 4) 需要开新仓或反手
    if stopped:
        sys.exit("[拒绝] STOP.flag 存在（本机已停用），不开新仓。平仓不受限")
    if pos["side"] != "flat":
        log(f"反手：{pos['side']} → {target}，先平仓（止损单先保留，平完再撤）")
        ex.close_position(symbol)
        ex.cancel_stop_orders(symbol)
        clear_script_pos()
        pos = ex.position(symbol)
        if pos["side"] != "flat":
            log("[警告] 平仓后仍有持仓，中止开仓以免反向叠加")
            return

    # [坑62] 开新仓前强制清空所有残留止损单并复核：反手/空仓分支若撤单失败，
    # 残留的 STOP_MARKET(closePosition=true) 会在新仓开出后误平，必须确保干净
    ex.cancel_stop_orders(symbol)
    left = ex.open_stop_orders(symbol)
    if left:
        sys.exit(f"[拒绝] 开仓前仍有 {len(left)} 张止损单未撤干净，"
                 f"中止开仓避免误平新仓：{left}")

    # 5) 满仓滚仓：名义 = 真实可用余额 × 杠杆 × 缓冲（留 3% 防 -2019 / 资金费）
    bal = ex.balance()
    notional = bal["available"] * lev * buf
    log(f"开{target}：可用 {bal['available']:.2f}U × {lev:g}x × {buf:g} = 名义 {notional:.2f}U")
    ex.open_position(symbol, target, notional, lev, margin_type=margin_type)
    after = ex.position(symbol)
    # [坑60] 开仓后挂止损一旦失败（如 -4120 / 网络 / 限流），就会留下【无止损裸仓】
    # —— 宁可这一轮不开，也绝不留裸仓。任何挂单异常都立即回滚平仓，再向上抛错。
    try:
        # 止损价校验：用状态机 stop_price，但若相对实际成交价方向不对则用成交价±sl×ATR 兜底
        if stop_px > 0:
            atr = snap.get("atr") or 0.0
            entry = float(after.get("entry") or snap["price"])
            ok = (stop_px < entry) if target == "long" else (stop_px > entry)
            if not ok and atr > 0:
                stop_px = entry - (1 if target == "long" else -1) * sl_mult * atr
                log(f"[兜底] 状态机止损价方向异常，按成交价±{sl_mult:g}×ATR 重算 stop={stop_px:,.2f}")
            if stop_px > 0:
                ex.place_stop_loss(symbol, target, stop_px)
            else:
                raise BinanceError(-1, "状态机止损价无效（<=0），拒绝留裸仓")
        else:
            raise BinanceError(-1, "状态机未给出止损价，拒绝开裸仓")
    except Exception as sl_err:                       # noqa: BLE001
        log(f"[高危] 挂止损失败：{sl_err} —— 立即回滚平仓，绝不留裸仓")
        try:
            ex.close_position(symbol)
            ex.cancel_stop_orders(symbol)
            log(f"回滚完成：{_fmt_pos(ex.position(symbol))}")
        except Exception as rb_err:                    # noqa: BLE001
            log(f"[严重] 回滚平仓也失败：{rb_err}！请立即人工核对持仓与止损单")
        clear_script_pos()
        raise
    # [坑66] 开仓成功且止损单已挂妥，才登记为「脚本自己的仓」，供后续账实核对
    save_script_pos({"side": target, "qty": after["qty"],
                     "entry": after["entry"], "stop": stop_px,
                     "at": int(time.time())})
    log(f"完成：{_fmt_pos(after)}")


def cmd_open(ex, e, cfg, direction, notional, lev):
    symbol = cfg.get("symbol", "BTCUSDT")
    # 本机先拦非法数值：notional=0 这类会被 `or 150` 吞掉的 bug 已修，
    # 但万一传入 0/负数，必须在连交易所之前就拒绝，绝不向下传递。
    if not (notional and notional > 0):
        sys.exit(f"[拒绝] 开仓名义必须大于 0，收到 {notional}")
    if not (lev and lev > 0):
        sys.exit(f"[拒绝] 杠杆倍数必须大于 0，收到 {lev}")
    pos = ex.position(symbol)
    if pos["side"] != "flat":
        sys.exit(f"[拒绝] 已有持仓 {_fmt_pos(pos)}，请先 close 或 sync")
    log(f"手动开{direction}：名义 {notional}U / {lev:g}x")
    order = ex.open_position(symbol, direction, notional, lev,
                             margin_type=e.get("margin_type", "CROSSED"))
    log(f"完成：{_fmt_pos(ex.position(symbol))}  "
        f"成交 {order.get('executedQty')} @ {float(order.get('avgPrice') or 0):,.2f}")


def cmd_close(ex, e, cfg):
    symbol = cfg.get("symbol", "BTCUSDT")
    log("手动平仓")
    order = ex.close_position(symbol)
    if order is None:
        log("本来就没有持仓")
        return
    log(f"完成：{_fmt_pos(ex.position(symbol))}  "
        f"成交 {order.get('executedQty')} @ {float(order.get('avgPrice') or 0):,.2f}")


def main():
    ap = argparse.ArgumentParser(description="BTC 策略实盘下单（默认测试网）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="查看策略与交易所状态")
    sub.add_parser("sync_state", help="跟随 step() 状态机（回测口径：8ATR止损+60h冷却+满仓滚仓）")
    sub.add_parser("sync", help="仅按 4h EMA 方向对齐（旧口径）")
    p_open = sub.add_parser("open", help="手动开仓")
    p_open.add_argument("direction", choices=["long", "short"])
    p_open.add_argument("notional", nargs="?", type=float, default=None)
    p_open.add_argument("--lev", type=float, default=None)
    sub.add_parser("close", help="手动平仓")
    args = ap.parse_args()

    cfg = L.load_cfg()

    trading = args.cmd != "status"        # status 只是查看，不写运行分隔线
    if trading:
        log(f"===== trade.py {args.cmd} 开始 =====", console=False)

    # [坑47] 下单类命令全程持锁：cron 与手动同时跑时，后一个直接跳过，
    # 绝不允许两个进程各自查到「空仓」然后各开一单。
    lock = OrderLock() if trading else None
    t0 = time.time()
    rc = 0
    try:
        if lock:
            lock.acquire()

        # [坑40] 停用时拒绝开新仓（放在「开始」之后，日志能留痕）。
        # 用 sys.exit：SystemExit 不被下面的 except 捕获，但 finally 仍会释放锁。
        if args.cmd == "open" and os.path.exists(os.path.join(L.HERE, "STOP.flag")):
            log("[拒绝] STOP.flag 存在（本机已停用），不开仓")
            sys.exit("[拒绝] STOP.flag 存在（本机已停用）。要开仓请先删除 live/STOP.flag")

        ex, e = build_client(cfg, allow_disabled=(args.cmd == "status"))

        # [坑51] 主网下单必须在日志和控制台都高亮告警。
        # status 已有「⚠ 主网」字样，但 sync/open/close 的下单日志与测试网
        # 长得一模一样——容易在「反正是测试网」的心态下放松警惕而误操作。
        if not ex.testnet:
            banner = ("[主网警告] ⚠⚠⚠ 当前连接【主网 fapi.binance.com】，"
                      "本命令将动用真实资金！⚠⚠⚠")
            print(banner, flush=True)
            log(banner)
            log("[主网警告] 请再次确认：symbol、名义、杠杆、方向都正确；"
                "测试请用 test_order.py（只连测试网）")

        if args.cmd == "status":
            cmd_status(ex, e, cfg)
        elif args.cmd == "sync_state":
            cmd_sync_state(ex, e, cfg)
        elif args.cmd == "sync":
            cmd_sync(ex, e, cfg)
        elif args.cmd == "open":
            # [坑49] 不能用 `x or default`：用户传 0 会被静默换成默认值，
            # 本该被拒绝的单会按默认名义下出去。
            top_lev = float(cfg.get("leverage", 2.0))
            notional = (args.notional if args.notional is not None
                        else float(e.get("notional_usdt", 150)))
            lev = (args.lev if args.lev is not None
                   else float(e.get("leverage", top_lev)))
            cmd_open(ex, e, cfg, args.direction, notional, lev)
        elif args.cmd == "close":
            cmd_close(ex, e, cfg)
    except RuntimeError as err:               # 锁未获取 / 其他并发保护
        log(f"[跳过] {err}")
        rc = 2
    except ValueError as err:                 # 配置值非法（如布尔写成字符串）
        log(f"[配置错误] {err}")
        rc = 2
    except BinanceError as err:
        log(f"[错误] {err}")
        if err.code == -1003:
            log("  → IP 被限流：带封禁时间的等解封；显示『权重耗尽』的约 1 分钟后重试。")
            log("    测试网对共享出口 IP 敏感，换手机热点可绕开。")
        rc = 1
    finally:
        if lock:
            lock.release()
        if trading:
            log(f"===== trade.py {args.cmd} 结束（{time.time() - t0:.1f}s）=====",
                console=False)
    return rc


if __name__ == "__main__":
    sys.exit(main())
