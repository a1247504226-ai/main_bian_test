"""批量拉取山寨币 1h K 线（含 USDT 成交额），用于「爆发点」策略多币回测。

输出：data/alts_1h/<SYMBOL>.npz，字段 ts/open/high/low/close/volume/qvol
数据源：Binance 公共行情镜像 data-api.binance.vision（免 key，无 429 限频压力）
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import numpy as np
import requests

BASE = "https://data-api.binance.vision"
START = "2022-01-01"
INTERVAL = "1h"
OUT_DIR = "data/alts_1h"
WORKERS = 6

SYMBOLS = [
    "BTCUSDT", "ETHUSDT",
    "WLDUSDT", "PEOPLEUSDT", "DOGEUSDT", "SOLUSDT", "PEPEUSDT", "WIFUSDT",
    "ORDIUSDT", "TRBUSDT", "RNDRUSDT", "INJUSDT", "FETUSDT", "TAOUSDT",
    "SUIUSDT", "TIAUSDT", "LINKUSDT", "AVAXUSDT", "ARBUSDT", "OPUSDT",
    "APTUSDT", "SHIBUSDT", "BONKUSDT", "FLOKIUSDT", "JUPUSDT", "SEIUSDT",
    "STXUSDT", "RUNEUSDT", "AAVEUSDT", "UNIUSDT", "ADAUSDT", "XRPUSDT",
    "ATOMUSDT", "NEARUSDT", "FILUSDT", "ICPUSDT", "HBARUSDT", "LTCUSDT",
    "BCHUSDT", "DOTUSDT", "GRTUSDT", "SANDUSDT", "MANAUSDT", "THETAUSDT",
    "AXSUSDT", "GALAUSDT", "CHZUSDT", "ZECUSDT", "ETCUSDT", "VETUSDT",
    "ALGOUSDT", "EGLDUSDT", "PYTHUSDT",
]


def to_ms(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def fetch_one(symbol: str, start_ms: int, end_ms: int, out_path: str) -> tuple:
    if os.path.exists(out_path):
        with np.load(out_path) as z:
            if len(z["ts"]) > 100 and z["ts"][-1] >= end_ms - 3 * 3600_000:
                return symbol, len(z["ts"]), "cached"

    s = requests.Session()
    cursor = start_ms
    chunks = []
    while cursor < end_ms:
        params = {"symbol": symbol, "interval": INTERVAL,
                  "startTime": cursor, "endTime": end_ms, "limit": 1000}
        data = None
        for attempt in range(4):
            try:
                r = s.get(BASE + "/api/v3/klines", params=params, timeout=25)
                r.raise_for_status()
                data = r.json()
                break
            except Exception:  # noqa: BLE001
                time.sleep(1.5 * (attempt + 1))
        if data is None:
            return symbol, 0, "failed"
        if not data:
            break
        arr = np.array([[float(x[0]), float(x[1]), float(x[2]), float(x[3]),
                         float(x[4]), float(x[5]), float(x[7])] for x in data], dtype=np.float64)
        chunks.append(arr)
        cursor = int(arr[-1, 0]) + 3600_000
        if len(arr) < 1000:
            break
    if not chunks:
        return symbol, 0, "empty"
    allarr = np.vstack(chunks)
    np.savez_compressed(out_path, ts=allarr[:, 0], open=allarr[:, 1], high=allarr[:, 2],
                        low=allarr[:, 3], close=allarr[:, 4], volume=allarr[:, 5], qvol=allarr[:, 6])
    return symbol, len(allarr), "ok"


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    start_ms = to_ms(START)
    end_ms = int(time.time() * 1000)
    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(fetch_one, sym, start_ms, end_ms, os.path.join(OUT_DIR, sym + ".npz")): sym
                for sym in SYMBOLS}
        for f in as_completed(futs):
            sym, n, status = f.result()
            done += 1
            if done % 10 == 0 or status != "ok":
                print(f"[{done}/{len(SYMBOLS)}] {sym} {n} bars {status} | {time.time()-t0:.0f}s", flush=True)
    print(f"[done] {done} symbols in {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
