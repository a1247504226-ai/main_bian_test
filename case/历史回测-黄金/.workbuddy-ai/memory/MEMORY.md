# 项目长期记忆 · 黄金趋势策略

## 定位
- 工作目录：`C:\Users\hongji\Downloads\Documents\新建文件夹 (2)\历史回测-黄金`
- 每日 14:45 由自动化跑 `gold_strategy.py`，推送买入/卖出信号到 656677027@qq.com；用户实际交易「场外黄金基金」（只做多，做空=空仓/赎回）。
- 解释器：`C:\Users\hongji\.workbuddy-ai\binaries\python\envs\default\Scripts\python.exe`

## 当前生效参数（2026-12-29 优化后，config.json）
- ma_slow=60, ma_fast=8, fail_bars=2, trail_atr=6.0, exit_bars=2, target_vol=0.15, fund_cost=0.001, cost=0.0004, intraday=true
- 口径：基金只做多 = `min(base,1) * (pos==1)`，回测成本 0.10%/边。
- 回测基准（2010-01~2026-12）：基金版年化 7.6%、回撤 -15.4%、夏普 0.76；期货多空 10.3%/-37.6%/0.72；买入持有 7.3%/-44.8%。
- 历史最优旧参数（勿回退）：ma_fast=10, trail_atr=3.0, exit_bars=1 → 5.4%/-19.8%/0.60。

## 经验
- 3ATR 吊灯止损对基金版伤害大（趋势中途被洗出），放宽到 6ATR 或关闭等价；`exit_bars=2` 减少假跌破。
- 参数搜索有过拟合风险：滚动前向重选参数不稳定；只做有邻域支撑的结构性改动。
- 场外基金 <7 天赎回 1.5% 惩罚极伤（优化前 55/114 笔 <7 天且全亏）；优先场内黄金ETF，其次场外 C 类。
- 脚本打印的「历史回测参考」在 fund_mode=true 时按基金只做多口径输出。
