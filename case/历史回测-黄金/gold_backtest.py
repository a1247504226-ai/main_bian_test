# -*- coding: utf-8 -*-
"""
黄金 AU 策略回测 / 风险档位表
复用 gold_strategy.py 的同一套信号逻辑，确保"回测=实盘"一致。
同时给出「期货多空版」与「基金只做多版」两个口径。

运行：python gold_backtest.py
输出：控制台风险档位表 + output/risk_dial.csv + output/equity_curve.png
"""
import os, sys, datetime
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np
import pandas as pd
from gold_strategy import (load_config, fetch_gold_daily, simulate,
                           equity_curve, metrics_from_eq)

BASE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(BASE, 'output')
os.makedirs(OUT_DIR, exist_ok=True)


def run(cfg, df=None):
    if df is None:
        df, src = fetch_gold_daily(cfg)
    else:
        src = 'cache'
    st = simulate(df, cfg)
    ls = metrics_from_eq(equity_curve(df, st, cfg['cost']))
    fd = metrics_from_eq(equity_curve(df, st, cfg.get('fund_cost', 0.001), fund_only=True))
    return df, st, ls, fd, src


def fmt(m):
    return (f"年化 {m['cagr']*100:5.1f}% | 总收益 {m['total']*100:7.1f}% | "
            f"最大回撤 {m['maxdd']*100:6.1f}% | 夏普 {m['sharpe']:.2f}")


def main():
    cfg = load_config()
    print('黄金 AU 策略回测（鱼身趋势 + 波动率目标 + 吊灯止损）')
    print(f"参数: MA{cfg['ma_slow']}/{cfg['ma_fast']}  fail_bars={cfg['fail_bars']}  "
          f"吊灯={cfg['trail_atr']}ATR  离场确认={cfg.get('exit_bars', 1)}根  ADX={cfg['adx_min']}")
    df, st, ls, fd, src = run(cfg)
    print(f"数据: {pd.Timestamp(df['date'].iloc[0]).date()} -> {pd.Timestamp(df['date'].iloc[-1]).date()}  "
          f"({len(df)} 根, 源:{src})")

    print('\n===== 当前配置 =====')
    print('期货多空版（成本 %.2f%%/边）: %s' % (cfg['cost'] * 100, fmt(ls)))
    print('基金只做多版（成本 %.2f%%/边）: %s' % (cfg.get('fund_cost', 0.001) * 100, fmt(fd)))

    print('\n===== 风险档位表 · 基金只做多（改 config.json 的 target_vol）=====')
    print(f"{'target_vol':>10} {'年化CAGR':>9} {'最大回撤':>9} {'夏普':>6} {'总收益':>10}")
    rows = []
    for tv in [0.08, 0.10, 0.12, 0.15, 0.18, 0.20, 0.25, 0.30]:
        c = dict(cfg); c['target_vol'] = tv
        _, _, _, mm, _ = run(c, df)
        print(f"{tv:10.2f} {mm['cagr']*100:8.1f}% {mm['maxdd']*100:8.1f}% "
              f"{mm['sharpe']:6.2f} {mm['total']*100:9.1f}%")
        rows.append(dict(target_vol=tv, cagr=mm['cagr'], maxdd=mm['maxdd'],
                         sharpe=mm['sharpe'], total=mm['total']))
    pd.DataFrame(rows).to_csv(os.path.join(OUT_DIR, 'risk_dial.csv'), index=False, encoding='utf-8-sig')

    # 画权益曲线（基金只做多 vs 买入持有）
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        dates = pd.to_datetime(df['date'])
        eqs = equity_curve(df, st, cfg.get('fund_cost', 0.001), fund_only=True)
        bh = np.cumprod(np.r_[1.0, st['close'][1:] / st['close'][:-1]])
        fig, ax = plt.subplots(figsize=(10, 4.2))
        ax.plot(dates, eqs / 1e4, color='#c0392b', lw=1.6,
                label=f"Trend strategy (CAGR {fd['cagr']*100:.1f}%, MaxDD {fd['maxdd']*100:.1f}%)")
        ax.plot(dates, bh * 100, color='#7f8c8d', lw=1.1, ls='--',
                label=f"Buy & hold (CAGR {(bh[-1]**(252/(len(bh)-1))-1)*100:.1f}%)")
        ax.set_title(f"Gold AU fund strategy (target_vol={cfg['target_vol']:.2f}, "
                     f"MA{cfg['ma_slow']}/{cfg['ma_fast']}, trail {cfg['trail_atr']}ATR, exit {cfg.get('exit_bars', 1)} bars)")
        ax.set_ylabel('Equity (10k RMB)'); ax.grid(alpha=0.3); ax.legend()
        p = os.path.join(OUT_DIR, 'equity_curve.png')
        fig.savefig(p, dpi=120, bbox_inches='tight'); plt.close(fig)
        print(f"\n权益曲线已保存: {p}")
    except Exception as e:
        print(f"\n(跳过绘图: {e})")


if __name__ == '__main__':
    main()
