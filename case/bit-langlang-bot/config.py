"""全局配置：交易所、品种、风控参数与策略参数。

所有参数都可以用环境变量或同目录 .env 文件覆盖，方便在测试网与实盘之间切换而不用改代码。
注意：字段默认值用 default_factory 延迟求值，这样 .env 加载后才生效。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List


def _env_str(name: str, default: str = "") -> str:
    v = os.getenv(name)
    return v if v not in (None, "") else default


def _env_float(name: str, default: float) -> float:
    v = os.getenv(name)
    try:
        return float(v) if v not in (None, "") else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    v = os.getenv(name)
    try:
        return int(v) if v not in (None, "") else default
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v in (None, ""):
        return default
    return v.strip().lower() not in ("0", "false", "no", "off")


@dataclass
class Config:
    # ---------- 交易所与运行模式 ----------
    exchange: str = field(default_factory=lambda: _env_str("EXCHANGE", "binanceusdm"))  # binanceusdm / okx
    testnet: bool = field(default_factory=lambda: _env_bool("TESTNET", True))
    api_key: str = field(default_factory=lambda: _env_str("EXCHANGE_API_KEY", ""))
    api_secret: str = field(default_factory=lambda: _env_str("EXCHANGE_API_SECRET", ""))
    # 测试网地址（Binance U 本位测试网 / OKX 模拟盘）
    testnet_fapi: str = field(default_factory=lambda: _env_str("TESTNET_FAPI_URL", "https://testnet.binancefuture.com/fapi/v1"))
    testnet_okx_header: bool = True  # OKX 模拟盘需要 x-simulated-trading: 1

    # ---------- 交易品种 ----------
    # 方向锚（只用来判断市场阶段，不交易）
    anchor_symbol: str = field(default_factory=lambda: _env_str("ANCHOR_SYMBOL", "BTC/USDT:USDT"))
    # 实际交易标的：热门山寨/次新由人工或榜单维护，先给一个默认列表
    symbols: List[str] = field(default_factory=lambda: [
        s.strip() for s in _env_str(
            "SYMBOLS", "BTC/USDT:USDT,ETH/USDT:USDT,SOL/USDT:USDT,DOGE/USDT:USDT"
        ).split(",") if s.strip()
    ])

    # ---------- 资金与仓位（三等份 + 固定仓位）----------
    total_capital: float = field(default_factory=lambda: _env_float("TOTAL_CAPITAL", 3000.0))   # 总资金 U，分成三份
    leverage: float = field(default_factory=lambda: _env_float("LEVERAGE", 5.0))                # 合约杠杆倍数（山寨<=5，BTC<=10）
    max_risk_per_trade: float = field(default_factory=lambda: _env_float("MAX_RISK_PER_TRADE", 0.02))  # 单笔最大亏损占总资金比例
    position_size: float = field(default_factory=lambda: _env_float("POSITION_SIZE", 0.0))      # 0=自动按三等份计算；>0 强制固定保证金 U

    # ---------- 策略参数 ----------
    signal_tf: str = field(default_factory=lambda: _env_str("SIGNAL_TF", "1m"))                # 小级别信号周期
    trend_tf: str = field(default_factory=lambda: _env_str("TREND_TF", "15m"))                 # 大级别方向周期
    patterns: str = field(default_factory=lambda: _env_str("PATTERNS", "box_breakout,momentum_launch"))  # 启用的形态
    box_lookback: int = field(default_factory=lambda: _env_int("BOX_LOOKBACK", 30))             # 箱体回看 K 线根数
    box_max_range: float = field(default_factory=lambda: _env_float("BOX_MAX_RANGE", 0.025))    # 箱体最大振幅（2.5%）
    breakout_buffer: float = field(default_factory=lambda: _env_float("BREAKOUT_BUFFER", 0.001))  # 突破缓冲（0.1%）
    vol_mult: float = field(default_factory=lambda: _env_float("VOL_MULT", 1.5))                # 突破 K 线量能倍数
    max_entry_dev: float = field(default_factory=lambda: _env_float("MAX_ENTRY_DEV", 0.0025))   # 市价追价上限
    # 形态二：主升浪启动
    momo_lookback: int = field(default_factory=lambda: _env_int("MOMO_LOOKBACK", 20))           # 近期高点回看根数
    momo_min_gain: float = field(default_factory=lambda: _env_float("MOMO_MIN_GAIN", 0.015))    # 近 N 根最小涨幅（1.5%）
    momo_max_extension: float = field(default_factory=lambda: _env_float("MOMO_MAX_EXTENSION", 0.02))  # 离 EMA20 最大偏离（2%）
    swing_lookback: int = field(default_factory=lambda: _env_int("SWING_LOOKBACK", 5))          # 5 分钟拐点回看根数
    stop_buffer: float = field(default_factory=lambda: _env_float("STOP_BUFFER", 0.0015))       # 止损缓冲（0.15%）
    only_long: bool = field(default_factory=lambda: _env_bool("ONLY_LONG", True))               # 只做多
    min_regime: int = field(default_factory=lambda: _env_int("MIN_REGIME", 0))                  # 最低允许的市场阶段：0=非冬季 1=春/夏 2=仅夏季
    htf: int = field(default_factory=lambda: _env_int("HTF", 0))                                # 大级别过滤（分钟）：0=关闭 240=4h 1440=日线
    roll: bool = field(default_factory=lambda: _env_bool("ROLL", False))                        # 滚仓：浮盈达到 roll_at_r 后加仓
    roll_at_r: float = field(default_factory=lambda: _env_float("ROLL_AT_R", 1.0))              # 浮盈达到多少 R 后加仓
    roll_ratio: float = field(default_factory=lambda: _env_float("ROLL_RATIO", 0.5))            # 每次加仓比例（相对原仓位）
    dyn_lev: bool = field(default_factory=lambda: _env_bool("DYN_LEV", False))                  # 动态杠杆：权益小用高杠杆，权益大降杠杆
    tp_frac: float = field(default_factory=lambda: _env_float("TP_FRAC", 0.0))                  # 分批止盈：达到 take_profit_r 先平掉该比例，剩余继续跑（0=关闭）
    max_stop_pct: float = field(default_factory=lambda: _env_float("MAX_STOP_PCT", 0.10))       # 止损幅度上限（10%）
    take_profit_r: float = field(default_factory=lambda: _env_float("TAKE_PROFIT_R", 2.0))      # 第一目标位 = R 倍数
    trail_after_r: float = field(default_factory=lambda: _env_float("TRAIL_AFTER_R", 1.0))      # 达到多少 R 后启用移动止损
    trail_enabled: bool = field(default_factory=lambda: _env_bool("TRAIL_ENABLED", True))       # 达到目标后不直接止盈，改用移动止盈
    trail_mode: str = field(default_factory=lambda: _env_str("TRAIL_MODE", "after_tp"))        # after_tp=原逻辑(到目标后追踪) / from_peak=到 trail_after_r 后从最高点回撤 trail_pct 平仓
    trail_pct: float = field(default_factory=lambda: _env_float("TRAIL_PCT", 0.006))            # 移动止盈回撤比例（0.6%）
    exchange_tp: bool = field(default_factory=lambda: _env_bool("EXCHANGE_TP", True))           # 实盘/测试网是否在交易所挂止盈单
    max_trades_per_day: int = field(default_factory=lambda: _env_int("MAX_TRADES_PER_DAY", 10)) # 每日最多开仓次数
    cooldown_sec: int = field(default_factory=lambda: _env_int("COOLDOWN_SEC", 300))            # 同标的开仓冷却秒数（平仓后）
    max_open_positions: int = field(default_factory=lambda: _env_int("MAX_OPEN_POSITIONS", 1))  # 同时持仓数量上限

    # ---------- 运行参数 ----------
    poll_sec: int = field(default_factory=lambda: _env_int("POLL_SEC", 5))                      # 轮询间隔（秒）
    fee_rate: float = field(default_factory=lambda: _env_float("FEE_RATE", 0.0005))             # 手续费率（taker）
    log_dir: str = field(default_factory=lambda: _env_str("LOG_DIR", "logs"))
    data_dir: str = field(default_factory=lambda: _env_str("DATA_DIR", "data"))
    dry_run: bool = field(default_factory=lambda: _env_bool("DRY_RUN", True))                   # True=只打印不真实下单
    allow_live: bool = field(default_factory=lambda: _env_bool("ALLOW_LIVE", False))            # 显式允许真实下单

    def validate(self) -> None:
        if not self.dry_run and not self.allow_live:
            raise SystemExit("拒绝真实下单：必须同时设置 DRY_RUN=0 和 ALLOW_LIVE=1")
        if not self.dry_run and (not self.api_key or not self.api_secret):
            raise SystemExit("缺少 EXCHANGE_API_KEY / EXCHANGE_API_SECRET")
        if self.max_stop_pct > 0.10:
            raise SystemExit("MAX_STOP_PCT 不允许超过 10%")
        if self.leverage > 10:
            raise SystemExit("LEVERAGE 不允许超过 10 倍")
        if self.position_size < 0:
            raise SystemExit("POSITION_SIZE 不能为负")
        valid = {"box_breakout", "momentum_launch"}
        for p in [x.strip() for x in self.patterns.split(",") if x.strip()]:
            if p not in valid:
                raise SystemExit(f"PATTERNS 含未知形态 {p}，可选: {sorted(valid)}")
        if self.max_trades_per_day < 1:
            raise SystemExit("MAX_TRADES_PER_DAY 至少为 1")
        if self.poll_sec < 1:
            raise SystemExit("POLL_SEC 至少为 1 秒")


def _load_dotenv(path: str) -> None:
    """极简 .env 加载：KEY=VALUE 逐行读取，不覆盖已存在的环境变量。不依赖第三方库。"""
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError as e:
        print(f"[warn] 读取 .env 失败: {e}")


def load_config() -> Config:
    _load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    cfg = Config()
    cfg.validate()
    return cfg
