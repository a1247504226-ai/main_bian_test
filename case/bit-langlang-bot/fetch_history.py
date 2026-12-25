"""历史 K 线下载器：分页拉取 Binance 公共镜像（data-api.binance.vision），断点续传，存 npz。

用法：
  python fetch_history.py --symbol BTCUSDT --interval 1m --start 2017-08-17 --out data/BTCUSDT_1m.npz
  python fetch_history.py --symbol BTCUSDT --interval 1m --resume     # 续传

说明：
  - 数据源 data-api.binance.vision 提供 2017 年至今的 1m K 线；
  - 每 1000 根一页，进度存在 <out>.progress 里，中断后 --resume 可继续；
  - 输出 npz：ts(ms) / open / high / low / close / volume 六个 float64 数组。
"""
from __future__ import annotations

import argparse
import os
import time
from datetime import datetime, timezone

import numpy as np
import requests

PUBLIC_BASE = "https://data-api.binance.vision"


def to_ms(date_str: str) -> int:
    """'2017-08-17' -> 毫秒时间戳（UTC 00:00）。"""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def main():
    p = argparse.ArgumentParser(description="下载 Binance 历史 K 线到 npz")
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--interval", default="1m")
    p.add_argument("--start", default="2017-08-17", help="UTC 日期 YYYY-MM-DD")
    p.add_argument("--end", default="", help="UTC 日期 YYYY-MM-DD，留空=现在")
    p.add_argument("--out", default="data/BTCUSDT_1m.npz")
    p.add_argument("--resume", action="store_true", help="从上次进度继续")
    args = p.parse_args()

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    prog_path = args.out + ".progress"

    start_ms = to_ms(args.start)
    end_ms = to_ms(args.end) if args.end else int(time.time() * 1000)

    # 断点续传：读取已下载的 npz 与进度
    chunks = []
    if args.resume and os.path.exists(args.out) and os.path.exists(prog_path):
        with np.load(args.out) as z:
            ts = z["ts"]
            chunks = [np.column_stack([z["ts"], z["open"], z["high"], z["low"], z["close"], z["volume"]])]
        with open(prog_path) as f:
            cursor = int(f.read().strip())
        print(f"[resume] 已有 {sum(len(c) for c in chunks)} 根，从 {datetime.fromtimestamp(cursor/1000, tz=timezone.utc)} 继续")
    else:
        cursor = start_ms

    s = requests.Session()
    t0 = time.time()
    total_new = 0

    while cursor < end_ms:
        params = {"symbol": args.symbol, "interval": args.interval, "startTime": cursor, "endTime": end_ms, "limit": 1000}
        for attempt in range(5):
            try:
                r = s.get(f"{PUBLIC_BASE}/api/v3/klines", params=params, timeout=30)
                r.raise_for_status()
                data = r.json()
                break
            except Exception as e:  # noqa: BLE001
                print(f"[warn] 请求失败({attempt+1}/5): {type(e).__name__}: {e}")
                time.sleep(2 * (attempt + 1))
        else:
            raise SystemExit("连续 5 次请求失败，已保存进度，可稍后 --resume")

        if not data:
            break
        arr = np.array([[float(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])] for x in data],
                       dtype=np.float64)
        chunks.append(arr)
        total_new += len(arr)
        cursor = int(arr[-1, 0]) + 1

        if len(arr) < 1000:
            break

        # 每 20 页落一次盘，防止中途崩了白跑
        if total_new % 20000 == 0:
            allarr = np.vstack(chunks) if len(chunks) > 1 else chunks[0]
            np.savez_compressed(args.out, ts=allarr[:, 0], open=allarr[:, 1], high=allarr[:, 2],
                                low=allarr[:, 3], close=allarr[:, 4], volume=allarr[:, 5])
            with open(prog_path, "w") as f:
                f.write(str(cursor))
            el = time.time() - t0
            print(f"[progress] {len(allarr)} 根 ({total_new} 新增) | {el:.0f}s | {total_new/el:.0f} 根/s", flush=True)

    allarr = np.vstack(chunks) if len(chunks) > 1 else chunks[0]
    np.savez_compressed(args.out, ts=allarr[:, 0], open=allarr[:, 1], high=allarr[:, 2],
                        low=allarr[:, 3], close=allarr[:, 4], volume=allarr[:, 5])
    with open(prog_path, "w") as f:
        f.write(str(cursor))
    print(f"[done] {len(allarr)} 根 -> {args.out}，耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
