"""
配置加载：.env 存密钥，config.yaml 存策略与风控参数
环境变量优先级高于 yaml（方便在 systemd 里覆盖）
"""
import os
from dataclasses import dataclass
from typing import List, Optional

import yaml

try:
    from dotenv import load_dotenv
    # 优先加载 bot 专用 .env.bot，避免和同目录其他程序（signal_executor 等）共用密钥
    _here = os.path.dirname(os.path.abspath(__file__))
    _loaded = False
    for _name in (".env.bot", ".env"):
        _p = os.path.join(_here, _name)
        if os.path.exists(_p):
            load_dotenv(_p, override=False)
            _loaded = True
            break
    if not _loaded:
        load_dotenv()
except ImportError:
    pass


@dataclass
class Config:
    # ---- 测试网密钥（testnet.binancefuture.com）----
    api_key: str = ""
    api_secret: str = ""
    # ---- 主网密钥（fapi.binance.com，真实资金）----
    mainnet_api_key: str = ""
    mainnet_api_secret: str = ""
    # ---- 环境开关 ----
    testnet: bool = True                 # True=测试网（默认），False=主网
    dry_run: bool = True
    # 下单
    leverage: int = 3                    # 下单杠杆
    margin_pct: float = 0.50             # 单笔保证金占权益比例
    provisional_sl_pct: float = 5.0      # 兜底止损百分比
    provisional_tp_pct: float = 7.0      # 兜底止盈百分比
    # 风控
    max_leverage: int = 3
    max_position_pct: float = 1.50       # 单笔名义敞口上限
    max_margin_pct: float = 0.50         # 单笔保证金上限
    # 2026-12-18：止损上限（%）。亏损侧止损距成交价超过此值时，
    # 自动收窄到此值（如频道给 -10.79% → 收窄到 -7%），避免单笔巨亏。
    # 0 表示关闭。只影响亏损侧，盈利侧保本/阶梯移损不受影响。
    max_sl_pct: float = 7.0
    # 2026-12-18：开仓滑点上限（%）。当前价偏离信号入场价超过此值就拒绝下单，
    # 避免信号延迟导致在高点追单（BLESS 滑点3.91%→成交即亏）。0 关闭。
    max_slip_pct: float = 1.0
    max_funding_rate_pct: float = 0.1
    # 2026-12-31：RSI(14,4h) 开仓过滤阈值（原硬编码）。>90 或 <10 任何方向都不开；
    # >80 不开空；<20 不开多。任一项填 0 表示关闭该条。
    rsi_extreme_hi: float = 90.0
    rsi_extreme_lo: float = 10.0
    rsi_overbought: float = 80.0
    rsi_oversold: float = 20.0
    max_total_margin_pct: float = 1.00   # 总保证金上限（1.00=允许满仓两仓）
    max_open_positions: int = 2
    max_symbol_exposure_pct: float = 1.50
    daily_loss_limit_pct: float = 0.20
    max_consecutive_losses: int = 2
    min_order_notional: float = 5.0
    allowed_symbols: Optional[List[str]] = None
    # 信号文本含这些词就跳过不开仓（这些票需要人工补仓判断，自动化跟不了）
    # 注意：轻仓不再跳过，改用 light_* 小仓位尝试（见下）
    skip_keywords: Optional[List[str]] = None
    # 轻仓信号：不跳过，用小仓位尝试。命中 light_keywords 时用
    # light_leverage 杠杆 + light_margin_pct 保证金，其余（止盈止损/入场位）照常
    light_keywords: Optional[List[str]] = None
    light_margin_pct: float = 0.10        # 轻仓保证金=权益的10%
    light_leverage: int = 3               # 轻仓杠杆，默认 3x（和常规一样，只仓位小）
    # 挂单（限价）信号是否跳过。频道发「挂单多 分批进场：3.13-3.08」时，
    # 市价开仓会开在当前价、偏离区间。
    # false = 限价跟单（2027-01-01 用户确认）：挂 LIMIT 单等成交，
    # 挂单价取区间保守侧（多=下沿/空=上沿），成交后自动挂保护。
    skip_limit_orders: bool = True
    # 限价挂单超时自动撤销（秒）。频道挂单计划一般几小时内有效，
    # 挂太久价格结构早已失效。默认 4 小时。
    limit_order_ttl_sec: int = 14400
    # 有未平仓位就不再开新仓（用户 2026-11-19 定稿，两频道同口径）。
    # 当天没平不开、隔天没平也不开 —— 只要账户还有仓，新信号一律跳过。
    # 2026-12-09：用户改口径——不满仓就能开新仓。
    skip_new_if_position_open: bool = False
    # 同币反向信号是否自动反手（先平旧仓再开新仓）。
    # false = 只告警跳过，避免误判导致双向亏损
    allow_reverse: bool = False
    # 告警
    tg_token: str = ""
    tg_chat_id: str = ""
    # 邮件通知（余额跨档提醒）
    smtp_server: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_to: str = ""
    smtp_max_retries: int = 3
    balance_alert_threshold: float = 2000.0   # 余额超过这个值开始提醒
    balance_alert_step: float = 2000.0        # 每跨一个步长发一次
    # TG 频道监听（Telethon）
    tg_api_id: int = 0
    tg_api_hash: str = ""
    tg_phone: str = ""
    tg_channel: str = ""
    tg_session: str = "tg_session"
    tg_proxy: str = ""           # 形如 http://127.0.0.1:7897，留空表示直连
    tpsl_ttl_sec: int = 90        # 止盈止损只收到一半时的等待秒数
    # 开仓信号最大时效（秒）。0 = 不检查。
    # 断线重连时 TG 会补发停机期间的旧消息，频道喊单价与现价可能差几个百分点，
    # 照着市价开进去等于一开仓就浮亏，还可能瞬间打穿止损 → 超时就跳过开仓
    max_signal_age_sec: int = 600
    # 巡检查真实持仓的间隔（秒）。只在有待管理仓位时才查，
    # 空闲时一个币安请求都不发。默认 5 分钟
    # 2026-12-08：默认 3 小时（原 5 分钟 → 1 小时 → 3 小时）。
    # 用户口径：启动时必对一次（_startup_reconcile），开仓后再对一次
    # （_force_reconcile），之后靠 TG 消息驱动；静默期 3 小时对账足够。
    # 2026-12-28：缩短到 10 分钟，交易所保护单平仓后能及时发现、补记盈亏、
    # 发平仓邮件（12-27 BLESSUSDT 12:44 被保本扫出，拖到 14:50 才被动发现）。
    # 仍然【只在有 pending 持仓时才巡检】，空仓零请求（见 trader.py 主循环）。
    # 每次查 positionRisk 权重 5，有仓时 10 分钟一次，空仓 0 权重。
    pos_check_interval: int = 600
    # 2026-12-28：主动保本触发阈值 0.5% → 1.5%。
    # 12-27 BLESSUSDT 浮盈 0.56% 就把止损推到成本+0.5%，2 分钟后正常回踩
    # 0.5% 被扫保本出局，随后一路上涨到 TP3。推迟到 1.5% 才上保本，
    # 保本价仍是成本+0.5%（频道口径不变），留出 1.0% 回踩缓冲。
    # 0 表示关闭。间隔 60 秒，WS 标记价缓存命中，零 REST 权重。
    auto_be_pct: float = 1.5
    profit_trail_min_pct: float = 0.3
    auto_be_check_sec: int = 60
    # 启动时是否查一次现有持仓（1 次请求）。默认关闭：启动完全零请求，
    # 想看重启后还有哪些仓，改成 true
    print_positions_on_start: bool = False
    # 运维
    state_dir: str = "state"
    log_dir: str = "logs"
    service_name: str = "tradebot"   # systemd 服务名（setup_full.sh 读取）
    mail_tag: str = ""                # 邮件标题前缀（如 TG1/TG2，区分两个 bot）
    no_signal_alert_min: int = 60     # 无信号超过N分钟提醒一次（0=关闭；零权重）
    health_port: int = 8080
    # serve 模式下主动 ping 币安做存活检测的间隔秒数。0 = 不主动 ping，
    # 完全「有信号才连币安」；>0 才每 N 秒探一次（探测失败会告警）。
    health_ping_interval: int = 0

    # ---------------- 环境相关（只读属性）----------------
    @property
    def active_api_key(self) -> str:
        """按 testnet 开关自动选对应环境的 key"""
        return self.api_key if self.testnet else self.mainnet_api_key

    @property
    def active_api_secret(self) -> str:
        return self.api_secret if self.testnet else self.mainnet_api_secret

    @property
    def has_active_keys(self) -> bool:
        """当前环境的 key + secret 是否都配齐（缺一不可）。

        主网首单前必须用它校验：只配 key 漏了 secret，能连上币安但签名必失败
        （-1022），到真下单才发现就晚了。
        """
        return bool((self.api_key and self.api_secret) if self.testnet
                    else (self.mainnet_api_key and self.mainnet_api_secret))

    @property
    def base_url(self) -> str:
        return ("https://testnet.binancefuture.com" if self.testnet
                else "https://fapi.binance.com")

    @property
    def env_name(self) -> str:
        return "测试网 TESTNET" if self.testnet else "主网 MAINNET（真实资金）"

    def missing_key_hint(self) -> str:
        """当前环境缺密钥时给提示"""
        if self.testnet:
            return "缺少测试网密钥：BINANCE_API_KEY / BINANCE_API_SECRET"
        return ("缺少主网密钥：BINANCE_MAINNET_API_KEY / BINANCE_MAINNET_API_SECRET"
                "（主网和测试网是两套 key，不能混用）")


def load_config(path: str = "config.yaml") -> Config:
    cfg = Config()

    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        # 只认 dataclass 真实字段：property（如 active_api_key）没有 setter，
        # 用户误写进 yaml 会直接 AttributeError 崩溃
        from dataclasses import fields as _dc_fields
        valid = {f.name for f in _dc_fields(Config)}
        # 布尔字段强制转换：yaml 里写 "false"（带引号）会被当成真值
        bool_fields = {"testnet", "dry_run", "skip_limit_orders",
                       "skip_new_if_position_open",
                       "allow_reverse", "print_positions_on_start"}
        for k, v in data.items():
            if k not in valid:
                continue
            if k in bool_fields:
                if isinstance(v, str):
                    v = v.strip().lower() in ("1", "true", "yes", "on")
                else:
                    v = bool(v)
            elif isinstance(v, str):
                # 2026-12-01：yaml 里数字写成带引号（margin_pct: "0.5"）会变成
                # 字符串，之后 `str <= int` 直接 TypeError 崩溃。按默认值类型强转。
                _default = getattr(cfg, k, None)
                _s = v.strip()
                try:
                    if isinstance(_default, bool):
                        v = _s.lower() in ("1", "true", "yes", "on")
                    elif isinstance(_default, int):
                        v = int(float(_s)) if _s else _default
                    elif isinstance(_default, float):
                        v = float(_s) if _s else _default
                except (ValueError, TypeError):
                    import logging as _lg
                    _lg.getLogger(__name__).warning(
                        "config.yaml 的 %s=%r 无法转成 %s，忽略改用默认值",
                        k, v, type(_default).__name__)
                    v = _default
            setattr(cfg, k, v)

    # 环境变量覆盖（字符串）
    env_map = {
        "BINANCE_API_KEY": "api_key",
        "BINANCE_API_SECRET": "api_secret",
        "BINANCE_MAINNET_API_KEY": "mainnet_api_key",
        "BINANCE_MAINNET_API_SECRET": "mainnet_api_secret",
        "TG_TOKEN": "tg_token",
        "TG_CHAT_ID": "tg_chat_id",
        "TG_API_HASH": "tg_api_hash",
        "TG_PHONE": "tg_phone",
        "TG_CHANNEL": "tg_channel",
        "TG_SESSION": "tg_session",
        "TG_PROXY": "tg_proxy",
        "SMTP_SERVER": "smtp_server",
        "SMTP_USER": "smtp_user",
        "SMTP_PASSWORD": "smtp_password",
        "SMTP_TO": "smtp_to",
    }
    for env, attr in env_map.items():
        if os.getenv(env):
            setattr(cfg, attr, os.getenv(env))

    # 环境变量覆盖（布尔/数值）
    def _bool(x):
        return x.lower() in ("1", "true", "yes", "on")

    for env, attr, cast in [
        ("TESTNET", "testnet", _bool),
        ("DRY_RUN", "dry_run", _bool),
        ("HEALTH_PORT", "health_port", int),
        ("HEALTH_PING_INTERVAL", "health_ping_interval", int),
        ("LEVERAGE", "leverage", int),
        ("MARGIN_PCT", "margin_pct", float),
        ("MAX_SL_PCT", "max_sl_pct", float),
        ("MAX_SLIP_PCT", "max_slip_pct", float),
    ("MAX_FUNDING_RATE_PCT", "max_funding_rate_pct", float),
        ("TG_API_ID", "tg_api_id", int),
        ("SMTP_PORT", "smtp_port", int),
        ("SMTP_MAX_RETRIES", "smtp_max_retries", int),
        ("BALANCE_ALERT_THRESHOLD", "balance_alert_threshold", float),
        ("BALANCE_ALERT_STEP", "balance_alert_step", float),
        ("SKIP_LIMIT_ORDERS", "skip_limit_orders", _bool),
        ("LIMIT_ORDER_TTL_SEC", "limit_order_ttl_sec", int),
        ("SKIP_NEW_IF_POSITION_OPEN", "skip_new_if_position_open", _bool),
        ("ALLOW_REVERSE", "allow_reverse", _bool),
        ("POS_CHECK_INTERVAL", "pos_check_interval", int),
        ("AUTO_BE_PCT", "auto_be_pct", float),
    ("PROFIT_TRAIL_MIN_PCT", "profit_trail_min_pct", float),
        ("AUTO_BE_CHECK_SEC", "auto_be_check_sec", int),
        ("PRINT_POSITIONS_ON_START", "print_positions_on_start", _bool),
    ]:
        raw = os.getenv(env)
        # .env 里留空的键（TG_API_ID=）会返回空字符串，不能直接 int('')
        if raw is None or raw.strip() == "":
            continue
        try:
            setattr(cfg, attr, cast(raw.strip()))
        except (ValueError, TypeError) as e:
            raise ValueError(f"环境变量 {env} 值非法: {raw!r} ({e})")

    # 配置自检
    if cfg.margin_pct <= 0 or cfg.margin_pct > 1:
        raise ValueError(f"margin_pct 必须在 (0, 1] 之间，当前 {cfg.margin_pct}")
    if cfg.leverage < 1:
        raise ValueError(f"leverage 必须 >= 1，当前 {cfg.leverage}")
    if cfg.leverage > cfg.max_leverage:
        raise ValueError(
            f"leverage({cfg.leverage}) 大于 max_leverage({cfg.max_leverage})，会被风控全部拒单")

    # 名义敞口上限自动跟随「杠杆 × 保证金」，
    # 否则改了 leverage 忘记改上限，会导致每一单都被风控拒绝
    derived_notional = cfg.margin_pct * cfg.leverage
    if cfg.max_position_pct + 1e-9 < derived_notional:
        cfg.max_position_pct = derived_notional
    if cfg.max_symbol_exposure_pct + 1e-9 < derived_notional:
        cfg.max_symbol_exposure_pct = derived_notional
    if cfg.max_margin_pct + 1e-9 < cfg.margin_pct:
        raise ValueError(
            f"max_margin_pct({cfg.max_margin_pct}) 小于 margin_pct({cfg.margin_pct})，"
            f"每一单都会被风控拒绝")

    # 日亏限制必须 >= 单笔止损，否则第一笔亏损就熔断，当天再也开不了仓
    single_loss_pct = derived_notional * cfg.provisional_sl_pct / 100
    if cfg.daily_loss_limit_pct + 1e-9 < single_loss_pct:
        raise ValueError(
            f"daily_loss_limit_pct({cfg.daily_loss_limit_pct*100:.1f}%) 小于单笔止损 "
            f"({single_loss_pct*100:.1f}% = {derived_notional:.2f}名义 × {cfg.provisional_sl_pct}%)，"
            f"第一笔止损就会触发熔断。建议改成 {single_loss_pct*2.5:.2f} 左右")

    # 连亏熔断也要能容纳至少 2 笔止损，否则等于每亏一笔就停
    if cfg.max_consecutive_losses < 2:
        raise ValueError(
            f"max_consecutive_losses({cfg.max_consecutive_losses}) 太小，"
            f"至少设 2（3x 下每笔止损亏 {single_loss_pct*100:.1f}% 权益）")

    # 环境自检：切到主网必须 key+secret 都配齐，否则一路报 -2015/-1022 很难排查
    if not cfg.testnet and not cfg.has_active_keys:
        import logging
        logging.getLogger(__name__).warning(
            "当前是主网模式，但主网 key/secret 没配齐，下单会失败（-2015/-1022）")

    return cfg
