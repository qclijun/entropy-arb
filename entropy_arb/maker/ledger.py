"""Append-only SQLite event ledger; all state the core trusts is derived from it.

Rows are never updated or deleted. Inventory is fills plus explicit
`reconcile_adjust` events; the venue's own figure is never adopted silently.
A fill id may appear only once per venue, so the
same fill arriving twice (push + REST, or a re-pulled page) is booked once.
"""
from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    from entropy_arb.maker.venue import Fill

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
        # running inventory: a full SUM per call made every step O(ledger size)
        self._inv: Dict[Tuple[str, str], float] = {}
        self._inv_seq = 0  # last row read; only rows past it are read on demand

    def close(self) -> None:
        self._db.close()

    def book_cancel_all(self, *, market: str, venue: str, requested_ts: float,
                        ack_ts: float, **data: Any) -> None:
        """Record receipt of a successful cancel-all response with its request time."""
        self.append("cancel_all", ts=ack_ts, market=market, venue=venue,
                    requested_ts=requested_ts, ack_ts=ack_ts, **data)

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

    def events(self, kind: Optional[str] = None, since_seq: int = 0) -> List[Dict[str, Any]]:
        sql = f"SELECT {', '.join(_COLS)}, data FROM events"
        where: List[str] = []
        args: List[Any] = []
        if kind is not None:
            where.append("kind = ?")
            args.append(kind)
        if since_seq:
            where.append("seq > ?")
            args.append(since_seq)
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = self._db.execute(sql + " ORDER BY seq", args)
        return [dict(zip(_COLS, r[:-1])) | json.loads(r[-1]) for r in rows]

    def book_fill(self, venue: str, f: "Fill", **extra: Any) -> bool:
        """Book a venue fill; False when it was already booked."""
        return self.append("fill", ts=f.ts, market=f.market, venue=venue, coid=f.coid,
                           fill_id=f.fill_id, side=f.side, px=f.px, qty=f.qty, fee=f.fee, **extra)

    def open_batch(self, market: str, venue: str, qty_tol: float = 1e-9) -> Dict[str, Any]:
        """Derive the single open batch from booked fills ordered by (ts, fill_id)."""
        fills = [e for e in self.events("fill") if e["market"] == market and e["venue"] == venue]
        fills.sort(key=lambda e: (float(e["ts"]), str(e["fill_id"])))
        net = 0.0
        batch_id: Optional[str] = None
        first_fill_ts: Optional[float] = None
        for e in fills:
            signed = float(e["qty"]) if e["side"] == "buy" else -float(e["qty"])
            new_net = net + signed
            if abs(new_net) <= qty_tol:
                new_net = 0.0
                batch_id = None
                first_fill_ts = None
            elif (abs(net) <= qty_tol
                  or (net > qty_tol and new_net < -qty_tol)
                  or (net < -qty_tol and new_net > qty_tol)):
                batch_id = e.get("batch_id") or e["coid"]
                first_fill_ts = float(e["ts"])
            net = new_net
        side = "buy" if net > qty_tol else ("sell" if net < -qty_tol else None)
        return {
            "net_qty": round(net, 12) if net else 0.0,
            "side": side,
            "batch_id": batch_id,
            "first_fill_ts": first_fill_ts,
            "fill_count": len(fills),
        }

    def book_funding(self, venue: str, settlement_id: str, *, ts: float, market: str,
                     amount: float, rate: Optional[float] = None) -> bool:
        """Book one funding settlement (positive = paid); False when already booked."""
        return self.append("funding", ts=ts, market=market, venue=venue,
                           fill_id=f"funding:{settlement_id}", amount=amount, rate=rate)

    def filled(self, venue: str, coid: str) -> float:
        """Booked fill quantity of one order."""
        (q,) = self._db.execute(
            "SELECT COALESCE(SUM(json_extract(data, '$.qty')), 0.0) FROM events"
            " WHERE kind = 'fill' AND venue = ? AND coid = ?", (venue, coid)).fetchone()
        return float(q)

    def save_cursor(self, ts: float, venue: str, market: str, cursor: Optional[str]) -> None:
        self.append("cursor", ts=ts, market=market, venue=venue, cursor=cursor)

    def last_cursor(self, venue: str, market: str) -> Optional[str]:
        row = self._db.execute(
            "SELECT json_extract(data, '$.cursor') FROM events WHERE kind = 'cursor'"
            " AND venue = ? AND market = ? ORDER BY seq DESC LIMIT 1", (venue, market)).fetchone()
        return row[0] if row else None

    def has_fill(self, venue: str, fill_id: str) -> bool:
        return self._db.execute("SELECT 1 FROM events WHERE venue = ? AND fill_id = ?",
                                (venue, fill_id)).fetchone() is not None

    def inventory(self, market: str, venue: str) -> float:
        """Net filled base quantity (buys positive)."""
        # reads only rows past the last one folded in, so writes from another Ledger on the
        # same file are picked up too; relies on the table being append-only (no UPDATE /
        # DELETE) with AUTOINCREMENT seq committed in order: a rewritten row would go unseen
        for seq, kind, mkt, ven, side, qty in self._db.execute(
                "SELECT seq, kind, market, venue, json_extract(data, '$.side'),"
                " json_extract(data, '$.qty') FROM events WHERE seq > ? ORDER BY seq",
                (self._inv_seq,)):
            if kind in ("fill", "reconcile_adjust"):
                key = (mkt, ven)
                signed = (1 if side == "buy" else -1) * float(qty or 0.0)  # NULL counts 0, as SUM did
                self._inv[key] = self._inv.get(key, 0.0) + signed
            self._inv_seq = seq
        return self._inv.get((market, venue), 0.0)

    def inflight(self, market: str, venue: str) -> float:
        """Signed unfilled quantity of orders sent but not yet final (buys positive)."""
        (net,) = self._db.execute(
            "SELECT COALESCE(SUM(CASE json_extract(i.data, '$.side') WHEN 'buy' THEN 1 ELSE -1 END"
            " * (json_extract(i.data, '$.qty') - COALESCE((SELECT SUM(json_extract(f.data, '$.qty'))"
            "    FROM events f WHERE f.kind = 'fill' AND f.venue = i.venue AND f.coid = i.coid), 0))), 0.0)"
            " FROM events i WHERE i.kind = 'intent' AND json_extract(i.data, '$.action') = 'place'"
            " AND i.market = ? AND i.venue = ? AND NOT EXISTS (SELECT 1 FROM events e"
            "    WHERE e.kind = 'order_final' AND e.venue = i.venue AND e.coid = i.coid)",
            (market, venue)).fetchone()
        return float(net)
