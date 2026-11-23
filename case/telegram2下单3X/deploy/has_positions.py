#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 auto_update.sh 用：判断当前是否有持仓。

退出码：
  0 = 没有持仓，可以安全更新
  1 = 有持仓，跳过本次更新
  2 = 查询失败（网络/key 问题），也跳过（保守）

只读，不下单、不改任何状态。
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from config import load_config
    from binance_futures import BinanceFutures

    cfg = load_config("config.yaml")
    if not cfg.active_api_key:
        print("未配置 API Key，视为无持仓")
        sys.exit(0)

    client = BinanceFutures(
        api_key=cfg.active_api_key,
        api_secret=cfg.active_api_secret,
        testnet=cfg.testnet,
        offline=False,
    )
    positions = client.get_positions()
    if positions:
        detail = ", ".join(
            f"{p['symbol']} {p['side']} {p['amount']}" for p in positions)
        print(f"有 {len(positions)} 个持仓: {detail}")
        sys.exit(1)
    print("无持仓")
    sys.exit(0)
except Exception as e:
    print(f"查询持仓失败: {e}")
    sys.exit(2)
