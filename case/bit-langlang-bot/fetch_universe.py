"""扩展币池：拉取 Binance 全市场 USDT 交易对 1h K 线（含成交额）。

只保留在 2024-07-01 之前已有行情的币（即 bit浪浪 实盘窗口内可交易的币），
排除稳定币、杠杆代币、锚定币。已有且覆盖到 2025-01 的 npz 自动跳过。
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import numpy as np
import requests

BASE = "https://data-api.binance.vision"
OUT_DIR = "data/alts_1h"
START = int(datetime(2022, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
END = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
CUTOFF = int(datetime(2024, 7, 1, tzinfo=timezone.utc).timestamp() * 1000)
WORKERS = 4

EXCLUDE = ("USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "EUR", "AEUR", "USDS",
           "USD1", "XUSD", "PAXG", "BTCB", "WBTC", "UP", "DOWN", "BULL", "BEAR")


def candidates():
    r = requests.get(BASE + "/api/v3/exchangeInfo", timeout=30)
    r.raise_for_status()
    out = []
    for s in r.json()["symbols"]:
        if s["quoteAsset"] != "USDT" or s["status"] != "TRADING":
            continue
        base = s["baseAsset"]
        sym = s["symbol"]
        if base in EXCLUDE or any(sym.endswith(x + "USDT") for x in EXCLUDE):
            continue
        out.append(sym)
    return sorted(set(out))


def first_ts(sym: str) -> int:
    s = requests.Session()
    for i in range(3):
        try:
            r = s.get(BASE + "/api/v3/klines",
                      params={"symbol": sym, "interval": "1h", "startTime": 0, "limit": 1}, timeout=15)
            if r.status_code == 200:
                d = r.json()
                if d:
                    return int(d[0][0])
            return 10 ** 18
        except Exception:  # noqa: BLE001
            time.sleep(1 + i)
    return 10 ** 18


def fetch_one(sym: str) -> tuple:
    path = os.path.join(OUT_DIR, sym + ".npz")
    if os.path.exists(path):
        with np.load(path) as z:
            if len(z["ts"]) > 100 and z["ts"][-1] >= END - 3 * 3600_000:
                return sym, len(z["ts"]), "cached"

    s = requests.Session()
    cursor = START
    chunks = []
    while cursor < END:
        data = None
        for attempt in range(4):
            try:
                r = s.get(BASE + "/api/v3/klines",
                          params={"symbol": sym, "interval": "1h",
                                  "startTime": cursor, "endTime": END, "limit": 1000}, timeout=25)
                r.raise_for_status()
                data = r.json()
                break
            except Exception:  # noqa: BLE001
                time.sleep(1.0 * (attempt + 1))
        if data is None:
            return sym, 0, "failed"
        if not data:
            break
        arr = np.array([[float(x[0]), float(x[1]), float(x[2]), float(x[3]),
                         float(x[4]), float(x[5]), float(x[7])] for x in data], dtype=np.float64)
        chunks.append(arr)
        cursor = int(arr[-1, 0]) + 3600_000
        if len(arr) < 1000:
            break
    if not chunks:
        return sym, 0, "empty"
    allarr = np.vstack(chunks)
    np.savez_compressed(path, ts=allarr[:, 0], open=allarr[:, 1], high=allarr[:, 2],
                        low=allarr[:, 3], close=allarr[:, 4], volume=allarr[:, 5], qvol=allarr[:, 6])
    return sym, len(allarr), "ok"


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    syms = candidates()
    print(f"[universe] 候选 {len(syms)} 个 USDT 交易对，探测上线时间...", flush=True)
    t0 = time.time()
    valid = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(first_ts, s): s for s in syms}
        for f in as_completed(futs):
            s = futs[f]
            if f.result() <= CUTOFF:
                valid.append(s)
    valid.sort()
    print(f"[universe] 2024-07 前上线: {len(valid)} 个 ({time.time()-t0:.0f}s)，开始拉 1h K线...", flush=True)

    done = ok = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = [ex.submit(fetch_one, s) for s in valid]
        for f in as_completed(futs):
            s, n, st = f.result()
            done += 1
            if st == "ok":
                ok += 1
            if done % 50 == 0 or st == "failed":
                print(f"[{done}/{len(valid)}] new={ok} last={s} {n} {st} | {time.time()-t0:.0f}s", flush=True)
    print(f"[done] 新增 {ok} / {len(valid)}，耗时 {time.time()-t0:.0f}s，总文件 {len(os.listdir(OUT_DIR))}", flush=True)


if __name__ == "__main__":
    main()
