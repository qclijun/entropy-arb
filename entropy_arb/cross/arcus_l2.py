"""Arcus l2OrderbookUpdates rebuilt offline from `tools/tickrec.py --arcus-l2` raw files.

Rules (docs.arcus.xyz, websocket → order-book sequence contiguity / resyncing, read 2026-12-09):
deltas carry absolute level sizes ("0" removes the level) and `lastSequenceId` steps by exactly 1;
any gap — including subscribe snapshot → first delta — is a missed update. A book is valid from a
snapshot (the `subscribed` frame or a recorded `rest_snapshot`) plus every later delta in order;
deltas seen while invalid are buffered so a REST snapshot that arrives after them can be rolled
forward. Events are only emitted while the book is valid; holes are reported, never papered over.

Snapshot depth: snapshots carry a limited number of levels per side (100 recorded), so levels
beyond the snapshot extremes are unknown until a delta touches them. Coverage (the price range
fully known from the snapshot, extended one tick at a time by deltas) tracks that boundary:
while the best bid/ask sits inside coverage the top is reliable; outside it, a pre-existing
level the stream never announced could be the true top (the 2026-12-11 dust-level case), so
the rebuilder reports a hole instead of a wrong top.
"""
from __future__ import annotations

import gzip
import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

Levels = Dict[float, float]


@dataclass
class Book:
    bids: Levels = field(default_factory=dict)
    asks: Levels = field(default_factory=dict)
    _top: Optional[tuple] = None                         # cached until the next load/apply

    def load(self, c: dict) -> None:
        self._top = None
        self.bids = {float(p): float(q) for p, q in c.get("bids") or [] if float(q) > 0}
        self.asks = {float(p): float(q) for p, q in c.get("asks") or [] if float(q) > 0}

    def apply(self, c: dict) -> None:
        self._top = None
        for side, levels in ((self.bids, c.get("bids") or []), (self.asks, c.get("asks") or [])):
            for p, q in levels:
                px, qty = float(p), float(q)
                if qty > 0:
                    side[px] = qty
                else:
                    side.pop(px, None)

    def top(self) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
        if self._top is not None:
            return self._top  # type: ignore[return-value]
        b = max(self.bids) if self.bids else None
        a = min(self.asks) if self.asks else None
        self._top = (b, (self.bids[b] if b is not None else None), a, (self.asks[a] if a is not None else None))
        return self._top  # type: ignore[return-value]


@dataclass
class Event:
    """One frame of the market, in recorded order. kind: 'book' (a delta applied while valid),
    'trade' (contents = list of fills), 'bbo', 'oracle', 'hole' (book invalid from here)."""
    wall_ms: int
    ts_us: Optional[int]          # engine time
    kind: str
    seq: Optional[int]
    contents: Any


def frames(paths: Iterable[str]) -> Iterator[Tuple[int, dict]]:
    for path in paths:
        try:
            with gzip.open(path, "rt") as f:
                for line in f:
                    wall, _, raw = line.rstrip("\n").split("\t", 2)
                    yield int(wall), json.loads(raw)
        except EOFError:               # the current day's file is still being written
            return


class Rebuilder:
    def __init__(self, market: str) -> None:
        self.market = market
        self.book = Book()
        self.valid = False
        self.seq: Optional[int] = None
        self.buffer: List[dict] = []
        self.holes = 0
        self.cov_ask_max: Optional[float] = None       # highest ask price known completely below
        self.cov_bid_min: Optional[float] = None       # lowest bid price known completely above
        self.tick_ask: Optional[float] = None
        self.tick_bid: Optional[float] = None

    @property
    def top_reliable(self) -> bool:
        """True when valid and the best bid/ask lie inside snapshot-covered range."""
        if not self.valid:
            return False
        b, _, a, _ = self.book.top()
        if a is not None and self.cov_ask_max is not None and a > self.cov_ask_max + 1e-9:
            return False
        if b is not None and self.cov_bid_min is not None and b < self.cov_bid_min - 1e-9:
            return False
        return True

    def _set_coverage(self) -> None:
        asks = sorted(self.book.asks)
        bids = sorted(self.book.bids)
        self.cov_ask_max = asks[-1] if asks else None
        self.cov_bid_min = bids[0] if bids else None
        self.tick_ask = min((y - x for x, y in zip(asks, asks[1:])), default=None)
        self.tick_bid = min((y - x for x, y in zip(bids, bids[1:])), default=None)

    def _apply(self, c: dict) -> None:
        """Apply a delta and extend coverage when a level lands exactly one tick out."""
        self.book.apply(c)
        for p, _q in c.get("asks") or []:
            px = float(p)
            if (self.cov_ask_max is not None and px > self.cov_ask_max and self.tick_ask
                    and abs(px - (self.cov_ask_max + self.tick_ask)) < 1e-9):
                self.cov_ask_max = px
        for p, _q in c.get("bids") or []:
            px = float(p)
            if (self.cov_bid_min is not None and px < self.cov_bid_min and self.tick_bid
                    and abs(px - (self.cov_bid_min - self.tick_bid)) < 1e-9):
                self.cov_bid_min = px

    def _roll_forward(self, snap_seq: int) -> bool:
        later = [d for d in self.buffer if d["lastSequenceId"] > snap_seq]
        if later and later[0]["lastSequenceId"] != snap_seq + 1:
            return False                                   # snapshot too old to bridge
        for d in later:
            if self.seq is not None and d["lastSequenceId"] != self.seq + 1:
                return False
            self._apply(d)
            self.seq = d["lastSequenceId"]
        return True

    def on_snapshot(self, c: dict, *, reset: bool = False) -> bool:
        """Returns True if the book became (or stays) valid."""
        snap_seq = c.get("lastSequenceId")
        if reset:
            if snap_seq is None:
                return self.valid
            if self.valid and self.seq is not None and snap_seq > self.seq + 1:
                self.holes += 1
            self.book = Book()
            self.book.load(c)
            self._set_coverage()
            self.seq = snap_seq
            self.valid = True
            self.buffer = []
            return True
        if self.valid:
            return True                                    # already in sync: deltas are authoritative
        book, seq = self.book, self.seq
        cov = (self.cov_ask_max, self.cov_bid_min, self.tick_ask, self.tick_bid)
        self.book = Book(); self.book.load(c); self._set_coverage(); self.seq = snap_seq
        if self.seq is not None and self._roll_forward(self.seq):
            self.valid, self.buffer = True, []
            return True
        self.book, self.seq = book, seq                    # keep waiting for a newer snapshot
        self.cov_ask_max, self.cov_bid_min, self.tick_ask, self.tick_bid = cov
        return False

    def on_delta(self, c: dict) -> bool:
        """Returns True if the delta was applied to a valid book."""
        s = c.get("lastSequenceId")
        if self.valid and self.seq is not None:
            if s == self.seq + 1:
                self._apply(c)
                self.seq = s
                return True
            if isinstance(s, int) and s <= self.seq:
                return False                               # already reflected in current snapshot/book
        if self.valid:
            self.valid = False
            self.holes += 1
        self.buffer.append(c)
        if len(self.buffer) > 200_000:                     # no bridging snapshot for a long time
            self.buffer = self.buffer[-100_000:]
        return False


def events(paths: Iterable[str], market: str) -> Iterator[Tuple[Event, Rebuilder]]:
    rb = Rebuilder(market)
    was_reliable = False
    for wall, m in frames(paths):
        if m.get("id") != market:
            continue
        ch, c = m.get("channel"), m.get("contents") or {}
        if ch == "l2OrderbookUpdates":
            typ = m.get("type")
            if typ in ("subscribed", "rest_snapshot"):
                was_valid, prev_seq, prev_holes = rb.valid, rb.seq, rb.holes
                rb.on_snapshot(c, reset=(typ == "subscribed"))
                if rb.holes > prev_holes:
                    yield Event(wall, c.get("timestamp"), "hole", rb.seq, c), rb
                if rb.top_reliable and (not was_valid or rb.seq != prev_seq):
                    yield Event(wall, c.get("timestamp"), "book", rb.seq, c), rb
                was_reliable = rb.top_reliable
            elif typ == "channel_data":
                was = rb.valid
                if rb.on_delta(c):
                    if rb.top_reliable:
                        yield Event(wall, c.get("timestamp"), "book", rb.seq, c), rb
                    elif was_reliable:
                        yield Event(wall, c.get("timestamp"), "hole", rb.seq, c), rb
                elif was and not rb.valid:
                    yield Event(wall, c.get("timestamp"), "hole", c.get("lastSequenceId"), c), rb
                was_reliable = rb.top_reliable
        elif ch == "trades" and m.get("type") == "channel_data":
            ts = c[0].get("timestamp") if c else None
            yield Event(wall, ts, "trade", c[0].get("sequenceNumber") if c else None, c), rb
        elif ch == "bbo" and m.get("type") in ("channel_data", "subscribed"):
            yield Event(wall, c.get("timestamp"), "bbo", c.get("lastSequenceId"), c), rb
        elif ch == "oraclePrices":
            yield Event(wall, None, "oracle", None, c), rb


def verify_against_bbo(paths: Iterable[str], market: str, keep: int = 50_000) -> dict:
    """Share of bbo frames whose top equals the rebuilt book at the same lastSequenceId
    (05's acceptance: >= 99.9%). bbo frames whose seq the rebuilt book never reached while
    valid are counted as `unverifiable`, not as matches."""
    tops: Dict[int, tuple] = {}
    order: List[int] = []
    pending: List[Tuple[int, tuple]] = []
    n = ok = unverifiable = 0
    mismatches: List[Tuple[int, tuple, tuple]] = []

    def check(seq: int, want: tuple) -> None:
        nonlocal n, ok, unverifiable
        got = tops.get(seq)
        if got is None:
            unverifiable += 1
            return
        n += 1
        if got == want:
            ok += 1
        elif len(mismatches) < 20:
            mismatches.append((seq, want, got))

    for ev, rb in events(paths, market):
        if ev.kind == "book" and ev.seq is not None:
            tops[ev.seq] = rb.book.top()
            order.append(ev.seq)
            if len(order) > keep:
                tops.pop(order.pop(0), None)
            still = []
            for s, want in pending:
                (check(s, want) if s <= ev.seq else still.append((s, want)))
            pending = still
        elif ev.kind == "bbo" and ev.seq is not None:
            c = ev.contents
            bid, ask = c.get("bestBid") or {}, c.get("bestAsk") or {}
            want = tuple(None if v is None else float(v)
                         for v in (bid.get("price"), bid.get("size"), ask.get("price"), ask.get("size")))
            if rb.valid and rb.seq is not None and ev.seq > rb.seq:
                pending.append((ev.seq, want))
            else:
                check(ev.seq, want)
    unverifiable += len(pending)
    return {"checked": n, "match": ok, "rate": ok / n if n else float("nan"),
            "unverifiable": unverifiable, "mismatches": mismatches}
