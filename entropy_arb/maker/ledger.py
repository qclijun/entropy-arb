"""Append-only SQLite event ledger; all state the core trusts is derived from it.

Rows are never updated or deleted. A fill id may appear only once, per venue, so the
same fill arriving twice (push + REST, or a re-pulled page) is booked once.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional

_COLS = ("seq", "ts", "kind", "market", "venue", "coid", "fill_id")

_DDL = """
CREATE TABLE IF NOT EXISTS events (
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    kind    TEXT NOT NULL,
    market  TEXT,
    venue   TEXT,
    coid    TEXT,
    fill_id TEXT,
    data    TEXT NOT NULL,
    UNIQUE (venue, fill_id)
)"""


class Ledger:
    def __init__(self, path: str) -> None:
        self._db = sqlite3.connect(path)
        self._db.execute(_DDL)
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def append(self, kind: str, *, ts: float, market: Optional[str] = None,
               venue: Optional[str] = None, coid: Optional[str] = None,
               fill_id: Optional[str] = None, **data: Any) -> bool:
        """Write one event; False when this venue's `fill_id` is already booked."""
        cur = self._db.execute(
            "INSERT INTO events (ts, kind, market, venue, coid, fill_id, data)"
            " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (ts, kind, market, venue, coid, fill_id, json.dumps(data)))
        self._db.commit()
        return cur.rowcount == 1

    def events(self, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = f"SELECT {', '.join(_COLS)}, data FROM events"
        rows = self._db.execute(sql + " WHERE kind = ? ORDER BY seq", (kind,)) if kind \
            else self._db.execute(sql + " ORDER BY seq")
        return [dict(zip(_COLS, r[:-1])) | json.loads(r[-1]) for r in rows]

    def inventory(self, market: str, venue: str) -> float:
        """Net filled base quantity (buys positive)."""
        (net,) = self._db.execute(
            "SELECT COALESCE(SUM(CASE json_extract(data, '$.side') WHEN 'buy' THEN 1 ELSE -1 END"
            " * json_extract(data, '$.qty')), 0.0)"
            " FROM events WHERE kind = 'fill' AND market = ? AND venue = ?",
            (market, venue)).fetchone()
        return float(net)
