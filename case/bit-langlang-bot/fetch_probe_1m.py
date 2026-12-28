"""拉取 60 笔交割单涉及标的的 1m 数据（2022-05~2022-12），用于复刻早期高频短线。"""
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import numpy as np
import requests

BASE = "https://data-api.binance.vision"
OUT = "data/probe_1m"
START = int(datetime(2022, 5, 1, tzinfo=timezone.utc).timestamp() * 1000)
END = int(datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
SYMS = ["ETHUSDT", "GMTUSDT", "LUNAUSDT", "FTMUSDT", "SANDUSDT"]


def fetch(sym):
    path = os.path.join(OUT, sym + ".npz")
    if os.path.exists(path):
        with np.load(path) as z:
            if len(z["ts"]) > 1000:
                return sym, len(z["ts"]), "cached"
    s = requests.Session()
    cur, chunks = START, []
    while cur < END:
        data = None
        for i in range(4):
            try:
                r = s.get(BASE + "/api/v3/klines",
                          params={"symbol": sym, "interval": "1m", "startTime": cur,
                                  "endTime": END, "limit": 1000}, timeout=25)
                r.raise_for_status()
                data = r.json()
                break
            except Exception:  # noqa: BLE001
                time.sleep(1.5 * (i + 1))
        if data is None:
            return sym, 0, "failed"
        if not data:
            break
        arr = np.array([[float(x[0]), float(x[1]), float(x[2]), float(x[3]),
                         float(x[4]), float(x[5]), float(x[7])] for x in data], dtype=np.float64)
        chunks.append(arr)
        cur = int(arr[-1, 0]) + 60_000
        if len(arr) < 1000:
            break
    if not chunks:
        return sym, 0, "empty"
    a = np.vstack(chunks)
    np.savez_compressed(path, ts=a[:, 0], open=a[:, 1], high=a[:, 2], low=a[:, 3],
                        close=a[:, 4], volume=a[:, 5], qvol=a[:, 6])
    return sym, len(a), "ok"


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=3) as ex:
        for f in as_completed([ex.submit(fetch, s) for s in SYMS]):
            print(f.result(), "%.0fs" % (time.time() - t0), flush=True)
