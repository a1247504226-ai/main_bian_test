"""交易日志：SQLite + CSV 双写，每笔交易可追溯。"""
from __future__ import annotations

import csv
import os
import sqlite3
import time
from typing import Optional

TRADE_FIELDS = [
    "id", "symbol", "side", "qty", "entry", "stop", "target", "exit_price", "pnl",
    "pnl_pct", "reason", "opened_at", "closed_at", "status", "mode", "fee",
]


class TradeLog:
    def __init__(self, log_dir: str = "logs"):
        os.makedirs(log_dir, exist_ok=True)
        self.db_path = os.path.join(log_dir, "trades.sqlite")
        self.csv_path = os.path.join(log_dir, "trades.csv")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._init()

    def _init(self):
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT, side TEXT, qty REAL, entry REAL, stop REAL, target REAL,
                exit_price REAL, pnl REAL, pnl_pct REAL, reason TEXT,
                opened_at TEXT, closed_at TEXT, status TEXT, mode TEXT, fee REAL
            )"""
        )
        self.conn.commit()
        if not os.path.exists(self.csv_path):
            with open(self.csv_path, "w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerow(TRADE_FIELDS)

    def open_trade(self, symbol: str, side: str, qty: float, entry: float, stop: float,
                   target: float, reason: str, mode: str) -> int:
        cur = self.conn.execute(
            """INSERT INTO trades (symbol, side, qty, entry, stop, target, reason, opened_at, status, mode)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)""",
            (symbol, side, qty, entry, stop, target, reason, _now(), mode),
        )
        self.conn.commit()
        return cur.lastrowid

    def close_trade(self, trade_id: int, exit_price: float, pnl: float, pnl_pct: float, fee: float = 0.0):
        self.conn.execute(
            """UPDATE trades SET exit_price=?, pnl=?, pnl_pct=?, closed_at=?, status='closed', fee=?
               WHERE id=?""",
            (exit_price, pnl, pnl_pct, _now(), fee, trade_id),
        )
        self.conn.commit()
        self._sync_csv()

    def open_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS n FROM trades WHERE status='open'").fetchone()
        return int(row["n"])

    def summary(self) -> dict:
        row = self.conn.execute(
            """SELECT COUNT(*) AS n, SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                      COALESCE(SUM(pnl), 0) AS pnl, COALESCE(AVG(pnl_pct), 0) AS avg_pct
               FROM trades WHERE status='closed'"""
        ).fetchone()
        n = int(row["n"] or 0)
        wins = int(row["wins"] or 0)
        return {
            "trades": n,
            "wins": wins,
            "win_rate": (wins / n) if n else 0.0,
            "pnl": float(row["pnl"] or 0.0),
            "avg_pct": float(row["avg_pct"] or 0.0),
        }

    def _sync_csv(self):
        rows = self.conn.execute("SELECT * FROM trades ORDER BY id").fetchall()
        with open(self.csv_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(TRADE_FIELDS)
            for r in rows:
                w.writerow([r[k] for k in TRADE_FIELDS])

    def close(self):
        self.conn.close()


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
