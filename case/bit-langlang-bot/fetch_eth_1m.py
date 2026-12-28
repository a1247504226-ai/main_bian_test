"""并行分片拉取 ETHUSDT 2017-08-17 至今的 1m K线，合并存 data/ETHUSDT_1m.npz。"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import numpy as np
import requests

BASE = "https://data-api.binance.vision"
START = int(datetime(2017, 8, 17, tzinfo=timezone.utc).timestamp() * 1000)
END = int(datetime.now(timezone.utc).timestamp() * 1000)
PARTS = 10
OUT = "data/ETHUSDT_1m.npz"
TMP = "data/_eth_parts"
STEP = 60000


def fetch_part(idx: int, s_ms: int, e_ms: int) -> tuple:
    path = os.path.join(TMP, f"p{idx:02d}.npz")
    if os.path.exists(path):
        with np.load(path) as z:
            return idx, len(z["ts"]), "cached"
    sess = requests.Session()
    cur, chunks = s_ms, []
    while cur < e_ms:
        data = None
        for attempt in range(5):
            try:
                r = sess.get(BASE + "/api/v3/klines",
                             params={"symbol": "ETHUSDT", "interval": "1m",
                                     "startTime": cur, "endTime": e_ms, "limit": 1000}, timeout=30)
                r.raise_for_status()
                data = r.json()
                break
            except Exception:  # noqa: BLE001
                time.sleep(1.5 * (attempt + 1))
        if data is None:
            return idx, 0, "failed"
        if not data:
            break
        arr = np.array([[float(x[0]), float(x[1]), float(x[2]), float(x[3]),
                         float(x[4]), float(x[5])] for x in data], dtype=np.float64)
        chunks.append(arr)
        cur = int(arr[-1, 0]) + STEP
        if len(arr) < 1000:
            break
    if not chunks:
        return idx, 0, "empty"
    a = np.vstack(chunks)
    np.savez_compressed(path, ts=a[:, 0], open=a[:, 1], high=a[:, 2],
                        low=a[:, 3], close=a[:, 4], volume=a[:, 5])
    return idx, len(a), "ok"


def main():
    os.makedirs(TMP, exist_ok=True)
    span = END - START
    bounds = [START + span * i // PARTS for i in range(PARTS + 1)]
    bounds = [(b // STEP) * STEP for b in bounds]
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(fetch_part, i, bounds[i], bounds[i + 1] - STEP) for i in range(PARTS)]
        for f in as_completed(futs):
            print(f.result(), "%.0fs" % (time.time() - t0), flush=True)
    chunks = []
    for i in range(PARTS):
        p = os.path.join(TMP, f"p{i:02d}.npz")
        if os.path.exists(p):
            with np.load(p) as z:
                chunks.append(np.column_stack([z["ts"], z["open"], z["high"], z["low"], z["close"], z["volume"]]))
    a = np.vstack(chunks)
    a = a[np.unique(a[:, 0], return_index=True)[1]]
    np.savez_compressed(OUT, ts=a[:, 0], open=a[:, 1], high=a[:, 2],
                        low=a[:, 3], close=a[:, 4], volume=a[:, 5])
    print(f"[done] {len(a)} bars -> {OUT} in {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
