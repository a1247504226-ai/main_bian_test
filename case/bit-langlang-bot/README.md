# Bit浪浪策略自动化交易机器人

按《Bit浪浪交易策略复盘与执行手册》里**能规则化的部分**实现的 Python 自动交易程序：
三等份资金 + 固定仓位、只做多、开仓必带止损（交易所条件单）、5 分钟拐点止损、箱体突破 / 主升浪启动两种形态、移动止盈。

> 只做执行与纪律自动化，**不保证盈利**。回测显示该近似规则在震荡市没有 edge（见下文），请先在测试网跑通链路。

## 文件

| 文件 | 作用 |
|---|---|
| `config.py` | 全部参数，环境变量 / `.env` 覆盖；默认 `DRY_RUN=1` 安全模式 |
| `strategy.py` | 信号：市场四季过滤 + 箱体突破 / 主升浪启动 + 5 分钟拐点止损 |
| `exchange.py` | ccxt 适配 binanceusdm / okx 测试网；条件单（STOP_MARKET / TAKE_PROFIT_MARKET） |
| `logger.py` | SQLite + CSV 双写交易日志（`logs/trades.sqlite`、`logs/trades.csv`） |
| `bot.py` | 主循环：开仓 → 交易所挂止损/止盈 → 持仓对账 → 冷却与每日次数限制 |
| `backtest.py` | 离线回测（数据源 data-api.binance.vision，与实盘同一套信号逻辑） |
| `.env.example` | 参数模板，复制为 `.env` 填写 |
| `start.bat` | Windows 一键菜单（模拟盘 / 测试网 / 回测 / 自检 / 主网） |

## 快速开始

```bash
pip install -r requirements.txt

# 1) 自检（连通性 / 余额 / 标的是否可交易）
python bot.py --check

# 2) 模拟盘（测试网行情，只打印不下单；不需要 API key）
python bot.py --once        # 只跑一轮
python bot.py               # 常驻

# 3) 离线回测
python backtest.py --symbol BTCUSDT --days 30 --out data/bt_btc.csv
python backtest.py --symbol ETHUSDT --days 30 --pattern momentum_launch

# 4) 测试网真实下单（虚拟资金）
#    先在 .env 里填 EXCHANGE_API_KEY / EXCHANGE_API_SECRET（测试网 key）
#    然后：TESTNET=1 DRY_RUN=0 ALLOW_LIVE=1 python bot.py
```

Windows 直接双击 `start.bat`，按菜单选。

## 安全设计

- **双重开关**：`DRY_RUN=1`（只打印）与 `ALLOW_LIVE=1`（允许真实下单）必须同时满足才会下真单，否则启动即退出。
- **止损在交易所**：开仓后立刻挂 `STOP_MARKET`（reduceOnly），进程崩溃/断网止损依然生效；止损单挂失败会**立刻市价平仓**，绝不留裸仓。
- **止盈也在交易所**：`TAKE_PROFIT_MARKET`（reduceOnly），`EXCHANGE_TP=0` 可关闭，改由程序轮询兜底。
- **单笔风险硬上限**：按止损距离 × 仓位计算理论亏损，超过 `TOTAL_CAPITAL × MAX_RISK_PER_TRADE` 直接跳过。
- **不追价**：现价偏离信号价超过 `MAX_ENTRY_DEV`（默认 0.25%）就放弃。
- **精度自适应**：数量按 `amount_to_precision`、价格按 tick 取整；下单前检查最小名义金额。
- **重启对账**：重启后先读日志恢复未平仓记录，再和交易所实际仓位对账（被条件单平掉的按最新价补记）。

## 参数速查（详见 `.env.example`）

| 参数 | 默认 | 含义 |
|---|---|---|
| `TOTAL_CAPITAL` | 3000 | 总资金 U，自动分 3 份，1 份做保证金 |
| `LEVERAGE` | 5 | 杠杆（山寨≤5，BTC≤10，代码硬限制≤10） |
| `MAX_RISK_PER_TRADE` | 0.02 | 单笔最大亏损占总资金 2% |
| `PATTERNS` | 两种都开 | `box_breakout` / `momentum_launch` |
| `MAX_STOP_PCT` | 0.10 | 止损幅度上限 10%（硬限制） |
| `TAKE_PROFIT_R` | 2.0 | 第一目标 = 2R |
| `TRAIL_ENABLED` | 1 | 到目标后改移动止盈 |
| `MAX_TRADES_PER_DAY` | 10 | 每日最多开仓次数 |
| `COOLDOWN_SEC` | 300 | 平仓后冷却 5 分钟 |
| `POLL_SEC` | 5 | 轮询间隔 |

## 回测结论（重要）

**9 年 1m 全量回测（2017-08-17 ~ 2026-12-25，491 万根 K 线，初始 3000U / 5x）：**

| 配置 | 笔数 | 胜率 | 盈亏比 | 利润因子 | 期末权益 | 年化 | 最大回撤 |
|---|---|---|---|---|---|---|---|
| 默认（2R 固定止盈 + 0.6% 追踪，固定仓位） | 10,851 | 48.0% | 0.72 | 0.67 | -64,815 | — | 爆仓 |
| `TRAIL_MODE=from_peak TRAIL_PCT=0.15`（让利润奔跑，固定） | 1,293 | 4.0% | 32.1 | 1.35 | 19,872 | 22.4% | 58.6% |
| + `HTF=240`（4h 多头过滤，固定） | 652 | 4.8% | 37.7 | 1.88 | 22,091 | 23.8% | 40.1% |
| + `HTF=1440`（日线多头过滤，固定） | 359 | 6.7% | 38.9 | 2.78 | 24,891 | 25.4% | 25.6% |
| **+ `HTF=1440` + `--compound`（复利）** | 359 | 6.7% | 28.5 | 2.04 | **261,305（+8610%）** | **61.2%** | 50.6% |
| + `HTF=1440` + `--compound` + `ROLL=1`（滚仓） | 851 | 2.5% | 58.6 | 1.48 | 294,247（+9708%） | 63.3% | 72.2% |
| + `HTF=240` + `--compound`（复利） | 652 | 4.8% | 25.6 | 1.28 | 58,870（+1862%） | 37.5% | 63.1% |
| + `HTF=240` + `--compound` + `ROLL=1` | 1,279 | 2.0% | 57.9 | 1.20 | 71,670（+2289%） | 40.4% | 84.5% |

**三个改动的作用：**
- **大级别过滤**（`HTF=1440`：日线 EMA20 > EMA60 且向上才做）：回撤从 58.6% 降到 25.6%，利润因子 1.35 → 2.78。**降回撤最有效**。
- **复利**（`--compound`：每笔按当前权益/3 算保证金）：9 年 3000U → 26.1 万 U（87 倍），年化 61.2%，回撤 50.6%。**放大收益的主力**。
- **滚仓**（`ROLL=1`：浮盈到 1R 加仓 50%，成本抬到加权均价、止损移到成本）：收益 98 倍略增，但回撤 72%，利润因子降到 1.48。**风险收益比不如不加**。

**推荐配置**：`HTF=1440 TRAIL_MODE=from_peak TRAIL_PCT=0.15 --compound`（日线过滤 + 复利，不加滚仓）。

**逐年（日线过滤 + 复利 + 滚仓）**：2017 +13,108 / 2018 -3,937 / 2019 +31,008 / 2020 +233 / 2021 +89,038 / 2022 -14,142 / 2023 -49,650 / 2024 +251,592 / 2025 +40,141 / 2026 -66,145 —— 收益集中在 2021 和 2024 两波牛市，其余年份回撤。

**风险提示**：
- 参数（`TRAIL_PCT=0.15`、`HTF=1440`、`ROLL_AT_R=1`）是在同一份 9 年数据上挑的，有过拟合风险；
- 回撤 50%~72%，复利下权益腰斩很常见，心理上极难拿住；
- 未计资金费率、滑点，滚仓的保证金占用未严格校验；
- 只测了 BTC，山寨币（bit浪浪 的主战场）收益空间大得多，但数据没拉。

7 天回测的 +461U 是样本偏差（那 7 天 BTC 从 42k 涨到 49k 单边上涨）。

## 长周期回测（9 年）

```bash
# 下载 2017 年至今 1m 数据（约 490 万根，断点续传，约 45 分钟）
python fetch_history.py --symbol BTCUSDT --interval 1m --start 2017-08-17 --out data/BTCUSDT_1m.npz

# 9 年回测（向量化预计算，约 9 秒）
python backtest_long.py --data data/BTCUSDT_1m.npz --out data/bt_9y_fixed.csv

# 让利润奔跑
TRAIL_MODE=from_peak TRAIL_PCT=0.15 python backtest_long.py --data data/BTCUSDT_1m.npz --out data/bt_9y_from_peak.csv

# 推荐配置：日线过滤 + 复利
HTF=1440 TRAIL_MODE=from_peak TRAIL_PCT=0.15 python backtest_long.py --data data/BTCUSDT_1m.npz --compound --out data/bt_9y_htf1d_compound.csv

# 加滚仓
HTF=1440 TRAIL_MODE=from_peak TRAIL_PCT=0.15 ROLL=1 python backtest_long.py --data data/BTCUSDT_1m.npz --compound --out data/bt_9y_htf1d_compound_roll.csv
```

参数覆盖用环境变量：`MIN_REGIME=2 TRAIL_MODE=from_peak TRAIL_PCT=0.15 python backtest_long.py ...`（见 `.env.example`）。

## 常见问题

- **本机连不上币安主网**：默认走 `testnet.binancefuture.com`；回测数据源 `data-api.binance.vision` 可直连。
- **OKX 模拟盘**：`.env` 里 `EXCHANGE=okx`、`TESTNET=1`，代码会自动加 `x-simulated-trading: 1` 头。
- **API key 权限**：只开合约交易，关闭提币，绑定 IP 白名单；测试网 key 与主网 key 绝不混用。
- **日志在哪**：`logs/bot.log`（运行日志）、`logs/trades.csv`（逐笔）、`logs/trades.sqlite`（原始库）。
