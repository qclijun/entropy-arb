"""Latency-modeled sub-second replay on Stage 0 raw frames using the live Core.

Replays `ondo.raw.tsv.gz` (`depthBooksPerps` + `tradesPerps`) and
`logs/ticks/<DAY>/lighter.SNDK.csv` through the exact `Core` class under a
calibrated network/execution latency model (`LatencyModel`), computing:
- time-weighted 0-5 bps reward score R(k) across k in {0, 0.5, 1.0, 2.0}
- per-fill Implementation Shortfall decomposition (edge, basis, latency, execution, fee)
- latency chain percentiles and stale-quote exposure
- strict ledger vs venue P&L and inventory reconciliation (<= $0.01)
"""
from __future__ import annotations

import asyncio
import bisect
import calendar
import csv
import heapq
import json
import math
import random
import time as tmod
import zlib
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from entropy_arb.book import OrderBook, floor_step
from entropy_arb.maker.core import Core, record_run
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.risk import L1
from entropy_arb.maker.strategy import _others, effective_ahead_depth
from entropy_arb.maker.venue import (
    ACCEPTED,
    CANCELED,
    FILLED,
    OPEN,
    REJECTED,
    REJECTED_POST_ONLY,
    Fill,
    MarketMeta,
    OrderRequest,
    OrderStatus,
)
from entropy_arb.maker.window import Weekend

# (server ts, bids, asks[, local recv ts]); with recv the replay perceives the book when it was received
OndoBookFrame = Union[Tuple[float, Dict[float, float], Dict[float, float]],
                      Tuple[float, Dict[float, float], Dict[float, float], float]]
OndoTradeFrame = Tuple[float, float, float, str]
LighterTickArrays = Tuple[List[float], List[float], List[float], List[float], List[float]]

# Event priorities at identical timestamps (market updates before local actions).
_EV_ONDO_BOOK = 0
_EV_LIGHTER_BOOK = 1
_EV_ONDO_ORDER_ACTIVATE = 2
_EV_ONDO_CANCEL_ARRIVE = 3
_EV_ONDO_TRADE = 4
_EV_ONDO_BOOK_SEEN = 5
_EV_LIGHTER_BOOK_SEEN = 6
_EV_ONDO_FILL_PUSH = 7
_EV_DIRECT_HEDGE = 8
_EV_LIGHTER_FILL_PUSH = 9
_EV_CORE_STEP = 10
_EV_LIGHTER_ALIVE = 11

_REWARD_KS = (0.0, 0.5, 1.0, 2.0)


def _sample_quantile(quantiles: Sequence[float], rng: random.Random) -> float:
    n = len(quantiles)
    if n == 1:
        return float(quantiles[0])
    pos = rng.random() * (n - 1)
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return float(quantiles[lo]) * (1.0 - frac) + float(quantiles[hi]) * frac


@dataclass(frozen=True)
class LatencyModel:
    """Physical network and exchange latencies calibrated from rtt.csv & live DB."""

    ondo_ws_ms: float = 15.0
    ondo_req_ms: float = 67.0
    ondo_rtt_ms: float = 133.0
    ondo_rest_fill_lag_ms: float = 50.0
    lighter_ws_ms: float = 59.0
    lighter_send_ack_ms: float = 140.0
    lighter_taker_ms: float = 300.0
    lighter_rest_fill_lag_ms: float = 1300.0
    direct_hedge_dispatch_ms: float = 7.0
    min_step_sec: float = 0.20
    ondo_query_ms: float = 0.0      # RTT charged to query_order (a REST GET live); 0 = legacy free
    ledger_append_ms: float = 0.0   # live Ledger.append commits to disk (~6.3 ms) and blocks the loop
    step_clock: bool = False        # advance clock() by step_rest_ms inside core.step() / fast_cancel()
    ondo_rtt_quantiles_ms: Tuple[float, ...] = ()
    reconcile_rest: bool = False    # charge REST RTTs for position() and margin_ratio() inside step()
    lighter_rest_ms: float = 0.0    # REST RTT charged to Lighter fetch_fills / query_order / reconcile
    lighter_place_quantiles_ms: Tuple[float, ...] = ()
    step_lag_quantiles_ms: Tuple[float, ...] = ()
    rng_seed: int = 0
    urgent_wake: bool = True
    fast_cancel: bool = True        # Core.fast_cancel on book pushes (live since 0d3cd78); False for older runs
    ondo_maker_fee_bps: float = 1.40

    @classmethod
    def for_cfg(cls, cfg: Mapping[str, Any], *, urgent_wake: bool = True,
                fast_cancel: bool = True) -> "LatencyModel":
        has_proxy = bool(cfg["hedge"].get("proxy"))
        return cls(
            lighter_ws_ms=30.0 if has_proxy else 59.0,
            lighter_send_ack_ms=83.0 if has_proxy else 140.0,
            urgent_wake=urgent_wake,
            fast_cancel=fast_cancel,
        )


def _iso_to_sec(s: Any) -> Optional[float]:
    if not isinstance(s, str) or not s.endswith("Z"):
        return None
    head, _, frac = s[:-1].partition(".")
    t = tmod.strptime(head, "%Y-%m-%dT%H:%M:%S")
    return calendar.timegm(t) + int((frac + "000000")[:6]) / 1e6


def _iter_lines(path: Path) -> Iterable[str]:
    if str(path).endswith(".gz"):
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        buf = ""
        with path.open("rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                try:
                    buf += dec.decompress(chunk).decode("utf-8", errors="replace")
                except zlib.error:
                    break
                lines = buf.split("\n")
                buf = lines.pop()
                for ln in lines:
                    yield ln
    else:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                yield ln.rstrip("\n")


def load_ondo_raw(
    path: str | Path,
    *,
    market: str = "SNDK-USD.P",
    t_min: float = float("-inf"),
    t_max: float = float("inf"),
    recv: bool = False,
) -> Tuple[List[OndoBookFrame], List[OndoTradeFrame]]:
    """Stream Stage 0 `ondo.raw.tsv.gz` into exchange-timestamped books and trades;
    `recv` adds each book's local receive time (column 1) so the replay sees it then."""
    books: List[OndoBookFrame] = []
    trades: List[OndoTradeFrame] = []
    p = Path(path)
    for line in _iter_lines(p):
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        try:
            msg = json.loads(parts[2])
        except ValueError:
            continue
        if msg.get("type") != "update":
            continue
        ch = msg.get("channel")
        if ch == "depthBooksPerps":
            for bk in msg.get("data") or []:
                if bk.get("market") != market:
                    continue
                ts = _iso_to_sec(bk.get("time"))
                if ts is None or not (t_min - 60.0 <= ts < t_max):
                    continue
                bids = {float(px): float(q) for px, q in bk.get("bids") or [] if float(q) > 0}
                asks = {float(px): float(q) for px, q in bk.get("asks") or [] if float(q) > 0}
                if bids or asks:
                    books.append((ts, bids, asks, int(parts[0]) / 1000.0) if recv else (ts, bids, asks))
        elif ch == "tradesPerps":
            for tr in msg.get("data") or []:
                if tr.get("market") != market:
                    continue
                ts = _iso_to_sec(tr.get("time"))
                agg = tr.get("aggressor_side")
                if ts is None or agg not in ("buy", "sell") or not (t_min <= ts < t_max):
                    continue
                px = float(tr["price"])
                sz = float(tr["size"])
                notional = float(tr.get("cost") or (px * sz))
                if px > 0 and notional > 0:
                    trades.append((ts, px, notional, agg))
    books.sort(key=lambda x: x[0])
    trades.sort(key=lambda x: x[0])
    return books, trades


def load_lighter_ticks(
    path: str | Path,
    *,
    t_min: float = float("-inf"),
    t_max: float = float("inf"),
    recv_lag_ms: Optional[float] = None,
) -> LighterTickArrays:
    """Load `logs/ticks/<DAY>/lighter.SNDK.csv` keyed by `srv_ms` (seconds). Lighter's srv_ms runs
    ~75 ms ahead of local receive time; with `recv_lag_ms` (pass lighter_ws_ms) ticks are keyed
    by recv_ms - recv_lag_ms instead, so the replay sees each tick exactly when it was received."""
    rows: List[Tuple[float, float, float, float, float]] = []
    with Path(path).open("r", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if not (r.get("srv_ms") and r.get("bid") and r.get("ask")):
                continue
            ts = int(r["srv_ms"]) / 1000.0 if recv_lag_ms is None \
                else (int(r["recv_ms"]) - recv_lag_ms) / 1000.0
            if not (t_min - 60.0 <= ts < t_max + 30.0):
                continue
            bid, ask = float(r["bid"]), float(r["ask"])
            if bid <= 0 or ask < bid:
                continue
            bsz = float(r.get("bid_sz") or 1.0)
            asz = float(r.get("ask_sz") or 1.0)
            rows.append((ts, bid, bsz, ask, asz))
    rows.sort(key=lambda x: x[0])
    return (
        [x[0] for x in rows],
        [x[1] for x in rows],
        [x[2] for x in rows],
        [x[3] for x in rows],
        [x[4] for x in rows],
    )


def load_lighter_alive_ts(
    path: str | Path,
    *,
    t_min: float = float("-inf"),
    t_max: float = float("inf"),
    min_gap_sec: float = 1.0,
) -> List[float]:
    """Stream `lighter.raw.tsv.gz` into downsampled local receive timestamps (seconds)
    to keep `seen_book.alive_ts` alive across quiet periods when BBO does not change."""
    out: List[float] = []
    last = float("-inf")
    for line in _iter_lines(Path(path)):
        p0 = line.split("\t", 1)[0]
        try:
            ts = int(p0) / 1000.0
        except ValueError:
            continue
        if ts < t_min or ts > t_max:
            continue
        if ts - last >= min_gap_sec:
            out.append(ts)
            last = ts
    out.sort()
    return out


@dataclass
class _SimOndoOrder:
    req: OrderRequest
    created_at: float
    filled: float = 0.0
    local_state: str = OPEN
    exch_active: bool = False
    canceled_requested: bool = False


class LatencyOndoVenue:
    """Ondo adapter with WS perception lag, REST transit lag, and matching engine book."""

    name = "ondo"

    def __init__(
        self,
        market: str,
        meta: MarketMeta,
        clock: Callable[[], float],
        lat: LatencyModel,
        schedule: Callable[[float, int, Any], None],
        *,
        on_urgent: Optional[Callable[[], None]] = None,
        future_book_fn: Optional[Callable[[float], Optional[OrderBook]]] = None,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.market = market
        self._meta = meta
        self.clock = clock
        self.lat = lat
        self._schedule = schedule
        self._on_urgent = on_urgent
        self._future_book = future_book_fn
        self._rng = rng or random.Random(lat.rng_seed)
        self.in_step: bool = True
        self.exch_book = OrderBook()
        self.seen_book = OrderBook()
        self._orders: Dict[str, _SimOndoOrder] = {}
        self._open_orders: Dict[str, _SimOndoOrder] = {}
        self._subs: List[Callable[[Fill], None]] = []
        self._rest_fills: List[Tuple[float, Fill]] = []
        self.exch_fills: List[Fill] = []
        self.exch_pos: float = 0.0
        self.exch_cash: float = 0.0
        self.total_fees: float = 0.0
        self.step_rest_ms: float = 0.0
        self.down_since: Optional[float] = None
        self.liquidating = False
        self.margin = 0.0
        self._fill_seq = 0
        self.on_place_check: Optional[Callable[[OrderRequest, OrderBook], None]] = None

    def apply_exch_book(self, bids: Dict[float, float], asks: Dict[float, float], ts_exch: float) -> None:
        self.exch_book.bids = dict(bids)
        self.exch_book.asks = dict(asks)
        self.exch_book.ready = bool(bids or asks)
        self.exch_book.last_update_ts = self.exch_book.alive_ts = ts_exch

    def apply_seen_book(self, bids: Dict[float, float], asks: Dict[float, float], ts_seen: float) -> None:
        self.seen_book.bids = dict(bids)
        self.seen_book.asks = dict(asks)
        self.seen_book.ready = bool(bids or asks)
        self.seen_book.last_update_ts = self.seen_book.alive_ts = ts_seen

    def activate_order(self, coid: str) -> None:
        o = self._orders.get(coid)
        if o is None or o.canceled_requested or o.local_state != OPEN:
            return
        o.exch_active = True

    def finish_cancel(self, coid: str) -> None:
        o = self._orders.get(coid)
        if o is None:
            return
        o.exch_active = False
        self._open_orders.pop(coid, None)
        if o.local_state == OPEN:
            o.local_state = CANCELED

    def deliver_push(self, fill: Fill) -> None:
        for cb in self._subs:
            cb(fill)

    def on_exch_trade(self, ts_exch: float, px: float, notional: float, aggressor: str) -> List[Fill]:
        step = self._meta.qty_step
        left = notional / px
        matched: List[Fill] = []
        for o in list(self._open_orders.values()):
            if not o.exch_active or o.local_state != OPEN:
                continue
            r = o.req
            if r.market != self.market or r.side == aggressor:
                continue
            if (px > r.px + 1e-9) if r.side == "buy" else (px < r.px - 1e-9):
                continue
            q = floor_step(min(r.qty - o.filled, left), step)
            if r.reduce_only:
                limit = floor_step(max(0.0, self.exch_pos if r.side == "sell" else -self.exch_pos), step)
                q = min(q, limit)
            if q <= 0:
                continue
            left -= q
            o.filled += q
            buy = r.side == "buy"
            self.exch_pos += q if buy else -q
            self.exch_cash += (-r.px * q) if buy else (r.px * q)
            fee = r.px * q * self.lat.ondo_maker_fee_bps / 1e4
            self.total_fees += fee
            self._fill_seq += 1
            f = Fill(f"{r.coid}:{self._fill_seq}", r.coid, self.market, r.side, r.px, q, ts_exch, fee=fee)
            self.exch_fills.append(f)
            self._rest_fills.append((ts_exch + self.lat.ondo_rest_fill_lag_ms / 1000.0, f))
            if r.qty - o.filled < step / 2:
                o.exch_active = False
                o.local_state = FILLED
                self._open_orders.pop(r.coid, None)
            self._schedule(ts_exch + self.lat.ondo_ws_ms / 1000.0, _EV_ONDO_FILL_PUSH, f)
            matched.append(f)
        return matched

    def open_orders(self) -> List[Tuple[OrderRequest, float]]:
        return [
            (o.req, o.req.qty - o.filled)
            for o in self._open_orders.values()
            if o.local_state == OPEN and o.req.post_only
        ]

    def active_exch_orders(self) -> List[Tuple[OrderRequest, float]]:
        return [
            (o.req, o.req.qty - o.filled)
            for o in self._open_orders.values()
            if o.exch_active and o.local_state == OPEN and o.req.post_only
        ]

    # ---- Venue contract ----
    def meta(self, market: str) -> MarketMeta:
        return self._meta

    def book(self, market: str) -> OrderBook:
        out = self.seen_book.copy()
        for r, left in self.open_orders():
            levels = out.bids if r.side == "buy" else out.asks
            levels[r.px] = levels.get(r.px, 0.0) + left
        return out

    def subscribe_fills(self, cb: Callable[[Fill], None]) -> None:
        self._subs.append(cb)

    def start_tasks(self, stop: Any, notify: Optional[Callable[[], None]] = None) -> List[Any]:
        return []

    def _crosses(self, req: OrderRequest, book: Optional[OrderBook]) -> bool:
        if book is None or not book.ready:
            return False
        best = book.best_ask() if req.side == "buy" else book.best_bid()
        if best is None:
            return False
        return req.px >= best - 1e-9 if req.side == "buy" else req.px <= best + 1e-9

    def _draw_ondo_rtt(self) -> float:
        if self.lat.ondo_rtt_quantiles_ms:
            return _sample_quantile(self.lat.ondo_rtt_quantiles_ms, self._rng)
        return self.lat.ondo_rtt_ms

    def _arrive(self) -> float:
        """Exchange arrival of an order call; the step's REST calls are serial, so it leaves
        only after the earlier ones in this step returned."""
        rtt_ms = self._draw_ondo_rtt()
        if self.lat.ondo_rtt_quantiles_ms:
            req_ms = rtt_ms * (self.lat.ondo_req_ms / self.lat.ondo_rtt_ms) if self.lat.ondo_rtt_ms > 0 else 0.5 * rtt_ms
        else:
            req_ms = self.lat.ondo_req_ms
        if self.lat.step_clock:
            t = self.clock() + req_ms / 1000.0
        else:
            t = self.clock() + (self.step_rest_ms + req_ms) / 1000.0
        self.step_rest_ms += rtt_ms
        return t

    async def place(self, req: OrderRequest) -> str:
        t_arrive = self._arrive()
        if self.on_place_check is not None:
            self.on_place_check(req, self.seen_book)
        arrive_book = self._future_book(t_arrive) if self._future_book is not None else self.exch_book
        if req.post_only and (self._crosses(req, self.seen_book) or self._crosses(req, arrive_book)):
            o = _SimOndoOrder(req, self.clock(), local_state=REJECTED)
            self._orders[req.coid] = o
            return REJECTED_POST_ONLY
        o = _SimOndoOrder(req, self.clock(), local_state=OPEN, exch_active=False)
        self._orders[req.coid] = o
        if not req.post_only:
            # IOC support if ever needed (e.g. L3 unwind)
            best = arrive_book.best_ask() if (arrive_book and req.side == "buy") else (
                arrive_book.best_bid() if arrive_book else None
            )
            if best is not None and (
                (req.px >= best - 1e-9) if req.side == "buy" else (req.px <= best + 1e-9)
            ):
                buy = req.side == "buy"
                self.exch_pos += req.qty if buy else -req.qty
                self.exch_cash += (-best * req.qty) if buy else (best * req.qty)
                fee = best * req.qty * 5.0 / 1e4
                self.total_fees += fee
                self._fill_seq += 1
                f = Fill(f"{req.coid}:{self._fill_seq}", req.coid, self.market, req.side, best, req.qty, t_arrive, fee=fee)
                self.exch_fills.append(f)
                self._rest_fills.append((t_arrive, f))
                o.filled = req.qty
                o.local_state = FILLED
            else:
                o.local_state = CANCELED
            return ACCEPTED
        self._open_orders[req.coid] = o
        self._schedule(t_arrive, _EV_ONDO_ORDER_ACTIVATE, req.coid)
        return ACCEPTED

    async def cancel(self, coid: str) -> bool:
        t_arrive = self._arrive()
        o = self._orders.get(coid)
        if o is None:
            return False
        o.canceled_requested = True
        self._schedule(t_arrive, _EV_ONDO_CANCEL_ARRIVE, coid)
        return True

    async def cancel_all(self, market: str) -> None:
        t_arrive = self._arrive()
        for _coid, o in list(self._open_orders.items()):
            if o.local_state == OPEN and o.req.market == market:
                o.canceled_requested = True
                self._schedule(t_arrive, _EV_ONDO_CANCEL_ARRIVE, _coid)

    async def query_order(self, coid: str) -> Optional[OrderStatus]:
        if self.lat.ondo_query_ms > 0.0:
            q_ms = (
                _sample_quantile(self.lat.ondo_rtt_quantiles_ms, self._rng)
                if self.lat.ondo_rtt_quantiles_ms
                else self.lat.ondo_query_ms
            )
            self.step_rest_ms += q_ms
        o = self._orders.get(coid)
        return OrderStatus(coid, o.local_state, o.filled) if o else None

    async def fetch_fills(self, market: str, cursor: Optional[str]) -> Tuple[List[Fill], Optional[str]]:
        self.step_rest_ms += self._draw_ondo_rtt()
        now = self.clock()
        start = end = int(cursor or 0)
        while end < len(self._rest_fills) and self._rest_fills[end][0] <= now:
            end += 1
        return [f for _, f in self._rest_fills[start:end] if f.market == market], str(end)

    async def position(self, market: str) -> float:
        if self.lat.reconcile_rest and self.in_step:
            self.step_rest_ms += self._draw_ondo_rtt()
        return self.exch_pos

    async def margin_ratio(self) -> float:
        if self.lat.reconcile_rest and self.in_step:
            self.step_rest_ms += self._draw_ondo_rtt()
        return self.margin

    def disconnected_at(self) -> Optional[float]:
        return self.down_since

    def in_liquidation(self) -> bool:
        return self.liquidating


@dataclass
class _SimHedgeOrder:
    status: OrderStatus
    terminal_at: float


class LatencyLighterVenue:
    """Lighter hedge adapter with WS lag, sendTx RTT, 300ms taker delay, and exact book fill."""

    name = "lighter"

    def __init__(
        self,
        market: str,
        meta: MarketMeta,
        clock: Callable[[], float],
        lat: LatencyModel,
        ticks: LighterTickArrays,
        schedule: Callable[[float, int, Any], None],
        *,
        ondo_venue: Optional[LatencyOndoVenue] = None,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.market = market
        self._meta = meta
        self.clock = clock
        self.lat = lat
        self._ts, self._bid, self._bsz, self._ask, self._asz = ticks
        self._schedule = schedule
        self._ondo = ondo_venue
        self._rng = rng or random.Random(lat.rng_seed)
        self.hedge_busy_until: float = float("-inf")
        self.seen_book = OrderBook()
        self._subs: List[Callable[[Fill], None]] = []
        self._orders: Dict[str, _SimHedgeOrder] = {}
        self._rest_fills: List[Tuple[float, Fill]] = []
        self.exch_fills: List[Fill] = []
        self.exch_pos: float = 0.0
        self.exch_cash: float = 0.0
        self.total_fees: float = 0.0
        self.send_stamps: Dict[str, Dict[str, float]] = {}
        self.down_since: Optional[float] = None
        self.liquidating = False
        self._fill_seq = 0

    def top_at(self, ts: float) -> Optional[Tuple[float, float, float, float]]:
        i = bisect.bisect_right(self._ts, ts) - 1
        if i < 0:
            return None
        return self._bid[i], self._bsz[i], self._ask[i], self._asz[i]

    def apply_seen_book(self, bid: float, bsz: float, ask: float, asz: float, ts_seen: float) -> None:
        self.seen_book.bids = {bid: bsz}
        self.seen_book.asks = {ask: asz}
        self.seen_book.ready = True
        self.seen_book.last_update_ts = self.seen_book.alive_ts = ts_seen

    def deliver_push(self, fill: Fill) -> None:
        for cb in self._subs:
            cb(fill)

    def meta(self, market: str) -> MarketMeta:
        return self._meta

    def book(self, market: str) -> OrderBook:
        return self.seen_book

    def subscribe_fills(self, cb: Callable[[Fill], None]) -> None:
        self._subs.append(cb)

    def start_tasks(self, stop: Any, notify: Optional[Callable[[], None]] = None) -> List[Any]:
        return []

    def _charge_rest(self, rtt_ms: float) -> float:
        t_cur = self.clock()
        if not self.lat.step_clock and self._ondo is not None:
            t_cur += self._ondo.step_rest_ms / 1000.0
        if self._ondo is not None:
            if self._ondo.in_step and self.hedge_busy_until > t_cur:
                self._ondo.step_rest_ms += (self.hedge_busy_until - t_cur) * 1000.0
                t_cur = self.hedge_busy_until
            if rtt_ms > 0.0 and self._ondo.in_step:
                self._ondo.step_rest_ms += rtt_ms
        if rtt_ms > 0.0:
            self.hedge_busy_until = max(self.hedge_busy_until, t_cur + rtt_ms / 1000.0)
        return t_cur

    async def place(self, req: OrderRequest) -> str:
        rtt_ms = (
            _sample_quantile(self.lat.lighter_place_quantiles_ms, self._rng)
            if self.lat.lighter_place_quantiles_ms
            else self.lat.lighter_rest_ms
        )
        t_send = self._charge_rest(rtt_ms)
        t_ack = t_send + self.lat.lighter_send_ack_ms / 1000.0
        t_fill = t_ack + self.lat.lighter_taker_ms / 1000.0
        self.send_stamps[req.coid] = {"t_send": t_send, "t_tx_ack": t_ack}

        top = self.top_at(t_fill)
        buy = req.side == "buy"
        filled_qty = 0.0
        avg_px: Optional[float] = None
        if top is not None:
            bid, _bsz, ask, _asz = top
            exec_px = ask if buy else bid
            crosses = (exec_px <= req.px + 1e-9) if buy else (exec_px >= req.px - 1e-9)
            if crosses:
                filled_qty = floor_step(req.qty, self._meta.qty_step)
                if filled_qty > 0:
                    avg_px = exec_px
                    self.exch_pos += filled_qty if buy else -filled_qty
                    self.exch_cash += (-exec_px * filled_qty) if buy else (exec_px * filled_qty)
                    self._fill_seq += 1
                    f = Fill(f"{req.coid}:{self._fill_seq}", req.coid, self.market, req.side,
                             exec_px, filled_qty, t_fill, fee=0.0)
                    self.exch_fills.append(f)
                    self._rest_fills.append((t_fill + self.lat.lighter_rest_fill_lag_ms / 1000.0, f))
                    self._schedule(t_fill + self.lat.lighter_ws_ms / 1000.0, _EV_LIGHTER_FILL_PUSH, f)

        state = FILLED if filled_qty >= req.qty - self._meta.qty_step / 2 else CANCELED
        terminal_at = t_fill + self.lat.lighter_ws_ms / 1000.0
        self._orders[req.coid] = _SimHedgeOrder(OrderStatus(req.coid, state, filled_qty, avg_px), terminal_at)
        self._schedule(terminal_at, _EV_CORE_STEP, "hedge_settle")
        return ACCEPTED

    async def cancel(self, coid: str) -> bool:
        return True

    async def cancel_all(self, market: str) -> None:
        pass

    async def query_order(self, coid: str) -> Optional[OrderStatus]:
        if self._ondo is not None and self._ondo.in_step and (
            self.lat.lighter_rest_ms > 0.0 or self.lat.lighter_place_quantiles_ms
        ):
            self._charge_rest(self.lat.lighter_rest_ms)
        o = self._orders.get(coid)
        if o is None:
            return None
        if self.clock() < o.terminal_at:
            return OrderStatus(coid, OPEN, 0.0)
        return o.status

    async def fetch_fills(self, market: str, cursor: Optional[str]) -> Tuple[List[Fill], Optional[str]]:
        if cursor is not None and self._ondo is not None and self._ondo.in_step and (
            self.lat.lighter_rest_ms > 0.0 or self.lat.lighter_place_quantiles_ms
        ):
            self._charge_rest(self.lat.lighter_rest_ms)
        now = self.clock()
        start = end = int(cursor or 0)
        while end < len(self._rest_fills) and self._rest_fills[end][0] <= now:
            end += 1
        return [f for _, f in self._rest_fills[start:end] if f.market == market], str(end)

    async def position(self, market: str) -> float:
        if self.lat.reconcile_rest and self._ondo is not None and self._ondo.in_step:
            self._charge_rest(self.lat.lighter_rest_ms)
        return self.exch_pos

    async def margin_ratio(self) -> float:
        if self.lat.reconcile_rest and self._ondo is not None and self._ondo.in_step:
            self._charge_rest(self.lat.lighter_rest_ms)
        return 0.0

    def disconnected_at(self) -> Optional[float]:
        return self.down_since

    def in_liquidation(self) -> bool:
        return self.liquidating


@dataclass
class TickReplayReport:
    name: str
    t_start: float
    t_end: float
    fills: int
    hedges: int
    ondo_notional: float
    net_pnl: float
    cost_per_10k: float
    bad_quotes: int
    exch_touch_sec: float
    stale_le_0bp_sec: float
    stale_lt_1bp_sec: float
    quoted_sec: float
    total_side_sec: float
    places: int
    cancels: int
    block_tot: List[float]
    block_q: List[float]
    block_rew: Dict[float, List[float]]
    is_fills: List[Dict[str, float]]
    lat_int_push: List[float]
    lat_tot: List[float]
    booked_ondo: float
    venue_ondo: float
    booked_lighter: float
    venue_lighter: float
    ledger_pnl: float
    venue_pnl: float
    reconcile_err: float
    risk_l2_plus: int
    raw_trace: List[Dict[str, Any]] = field(default_factory=list)


def _check_bad_seen_quotes(core: Core, ondo: LatencyOndoVenue, cfg_quote: Mapping[str, Any], now: float) -> int:
    if core.gate.level >= L1:
        return 0
    seen = ondo.seen_book
    mid = seen.mid()
    if mid is None or now - seen.alive_ts > cfg_quote["t_stale_book_sec"]:
        return 0
    if seen.best_bid() is not None and seen.best_ask() is not None and seen.best_bid() >= seen.best_ask():  # type: ignore[operator]
        return 0
    bad = 0
    ahead_min = effective_ahead_depth(cfg_quote, ondo.meta(ondo.market))
    t_rest = float(core.cfg["lifecycle"]["t_min_rest_sec"])
    for side, order in core.lifecycle.live.items():
        if order.state == "cancel_pending":
            continue
        buy = side == "buy"
        same = seen.bids if buy else seen.asks
        if not same:
            continue
        touch = max(same) if buy else min(same)
        at_touch = order.px >= touch - 1e-9 if buy else order.px <= touch + 1e-9
        ahead = sum(p * q for p, q in same.items() if (p > order.px if buy else p < order.px))
        dist = (-1 if buy else 1) * (order.px - mid) / mid * 1e4
        if at_touch:
            bad += 1
        elif now - order.placed_at >= t_rest and (ahead < ahead_min - 1e-9 or dist > cfg_quote["d_cap_bps"] + 1e-9):
            bad += 1
    return bad


async def run_tick_replay(
    name: str,
    cfg: Mapping[str, Any],
    cfg_hash: str,
    ondo_books: Sequence[OndoBookFrame],
    ondo_trades: Sequence[OndoTradeFrame],
    lighter_ticks: LighterTickArrays,
    lat: LatencyModel,
    *,
    t_min: float = float("-inf"),
    t_max: float = float("inf"),
    weekend: Optional[Weekend] = None,
    ledger: Optional[Ledger] = None,
    extra_bad_check: Optional[Callable[[OrderRequest, OrderBook], None]] = None,
    init_ondo_pos: float = 0.0,
    init_lighter_pos: float = 0.0,
    lighter_alive_ts: Optional[Sequence[float]] = None,
) -> TickReplayReport:
    """Replay recorded Stage 0 frames through the live `Core` under `lat`."""
    if not ondo_books:
        raise ValueError("ondo_books must not be empty")
    t0 = max(t_min, ondo_books[0][0])
    t1 = min(t_max, ondo_books[-1][0])
    if t1 <= t0:
        raise ValueError(f"empty replay window [{t0}, {t1}]")

    market = cfg["maker"]["market"]
    hmarket = cfg["hedge"]["market"]
    s, h = cfg["sim"], cfg["sim_hedge"]
    ledger = ledger or Ledger(":memory:")

    heap: List[Tuple[float, int, int, Any]] = []
    seq = 0

    def schedule(ts: float, kind: int, payload: Any = None) -> None:
        nonlocal seq
        seq += 1
        heapq.heappush(heap, (ts, seq, kind, payload))

    book_ts = [b[0] for b in ondo_books]

    def future_ondo_book(t_query: float) -> Optional[OrderBook]:
        i = bisect.bisect_right(book_ts, t_query) - 1
        if i < 0:
            return None
        b = OrderBook()
        b.bids = dict(ondo_books[i][1])
        b.asks = dict(ondo_books[i][2])
        b.ready = bool(b.bids or b.asks)
        b.last_update_ts = b.alive_ts = ondo_books[i][0]
        return b

    now = t0
    rng = random.Random(lat.rng_seed)
    ondo: LatencyOndoVenue
    sim_clock: Callable[[], float] = (
        (lambda: now + ondo.step_rest_ms / 1000.0) if lat.step_clock else (lambda: now)
    )
    ondo = LatencyOndoVenue(
        market,
        MarketMeta(s["qty_step"], s["min_notional_usd"], s["price_tick"]),
        clock=sim_clock,
        lat=lat,
        schedule=schedule,
        future_book_fn=future_ondo_book,
        rng=rng,
    )
    if extra_bad_check is not None:
        ondo.on_place_check = extra_bad_check
    lighter = LatencyLighterVenue(
        hmarket,
        MarketMeta(h["qty_step"], h["min_notional_usd"], h["price_tick"], h["min_qty"]),
        clock=sim_clock,
        lat=lat,
        ticks=lighter_ticks,
        schedule=schedule,
        ondo_venue=ondo,
        rng=rng,
    )

    # Seed initial books immediately prior to t0 so Core starts on live market state.
    i_ob = bisect.bisect_right(book_ts, t0) - 1
    if i_ob >= 0:
        ondo.apply_exch_book(ondo_books[i_ob][1], ondo_books[i_ob][2], ondo_books[i_ob][0])
        ondo.apply_seen_book(ondo_books[i_ob][1], ondo_books[i_ob][2], t0)
    top0 = lighter.top_at(t0)
    if top0 is not None:
        lighter.apply_seen_book(top0[0], top0[1], top0[2], top0[3], t0)

    start_omid = ondo.exch_book.mid()
    start_lmid = (top0[0] + top0[2]) / 2.0 if top0 is not None else None
    if start_omid is None:
        start_omid = start_lmid
    if start_lmid is None:
        start_lmid = start_omid
    seed_cash = 0.0
    if abs(init_ondo_pos) > 1e-12:
        ondo.exch_pos = init_ondo_pos
        if start_omid is not None:
            ondo.exch_cash = -init_ondo_pos * start_omid
            seed_cash += ondo.exch_cash
        ledger.append(
            "reconcile_adjust", ts=t0 - 1e-6, market=market, venue=ondo.name,
            source="replay_seed", side="buy" if init_ondo_pos > 0 else "sell",
            qty=abs(init_ondo_pos), deviation=init_ondo_pos, booked=0.0, venue_position=init_ondo_pos,
        )
    if abs(init_lighter_pos) > 1e-12:
        lighter.exch_pos = init_lighter_pos
        if start_lmid is not None:
            lighter.exch_cash = -init_lighter_pos * start_lmid
            seed_cash += lighter.exch_cash
        ledger.append(
            "reconcile_adjust", ts=t0 - 1e-6, market=hmarket, venue=lighter.name,
            source="replay_seed", side="buy" if init_lighter_pos > 0 else "sell",
            qty=abs(init_lighter_pos), deviation=init_lighter_pos, booked=0.0, venue_position=init_lighter_pos,
        )

    for ob in ondo_books:
        if t0 < ob[0] < t1:
            schedule(ob[0], _EV_ONDO_BOOK, ob)
    for tr in ondo_trades:
        if t0 <= tr[0] < t1:
            schedule(tr[0], _EV_ONDO_TRADE, tr)
    lt_ts, lt_bid, lt_bsz, lt_ask, lt_asz = lighter_ticks
    for idx, ts in enumerate(lt_ts):
        if t0 < ts < t1:
            schedule(ts, _EV_LIGHTER_BOOK, (ts, lt_bid[idx], lt_bsz[idx], lt_ask[idx], lt_asz[idx]))
    if lighter_alive_ts:
        for ts in lighter_alive_ts:
            if t0 < ts < t1:
                schedule(ts, _EV_LIGHTER_ALIVE, None)

    if lat.ledger_append_ms:
        # a synchronous disk commit delays whatever the caller sends next
        def _timed_append(*a: Any, _orig: Callable[..., Any] = ledger.append, **k: Any) -> Any:
            ondo.step_rest_ms += lat.ledger_append_ms
            return _orig(*a, **k)
        ledger.append = _timed_append  # type: ignore[method-assign]
    core = Core(ondo, lighter, ledger, dict(cfg), clock=sim_clock, weekend=weekend, passive_pull_sec=1.0)
    if lat.step_clock and (lat.lighter_place_quantiles_ms or lat.lighter_rest_ms > 0.0):
        _orig_hedge = core._hedge_step_locked

        async def _timed_hedge(*a: Any, **k: Any) -> None:
            if ondo.in_step:
                t_cur = now + ondo.step_rest_ms / 1000.0
                if lighter.hedge_busy_until > t_cur:
                    ondo.step_rest_ms += (lighter.hedge_busy_until - t_cur) * 1000.0
            await _orig_hedge(*a, **k)

        core._hedge_step_locked = _timed_hedge  # type: ignore[method-assign]
    record_run(ledger, now, dict(cfg), cfg_hash)
    ondo.in_step = False
    await core.start()
    ondo.step_rest_ms = 0.0
    lighter.hedge_busy_until = float("-inf")

    n_blk = max(1, int(math.floor((t1 - t0) / 300.0)) + 1)
    blk_tot = [0.0] * n_blk
    blk_q = [0.0] * n_blk
    blk_rew: Dict[float, List[float]] = {k: [0.0] * n_blk for k in _REWARD_KS}
    exch_touch_sec = 0.0
    stale_le_0bp_sec = 0.0
    stale_lt_1bp_sec = 0.0
    bad_quotes = 0
    basis_hist: Deque[Tuple[float, float]] = deque()
    last_basis_sample = float("-inf")
    med_b: Optional[float] = None
    prev_t = t0

    core_busy_until = t0
    last_seen_ondo_ts = float("-inf")
    last_step_at = float("-inf")
    wake_pending = False
    urgent_pending = False
    scheduled_step_at: Optional[float] = None

    def request_step(urgent_flag: bool = False) -> None:
        nonlocal wake_pending, urgent_pending, scheduled_step_at
        wake_pending = True
        if urgent_flag and lat.urgent_wake:
            urgent_pending = True
        if urgent_pending:
            target = max(now, core_busy_until)
        else:
            target = max(now, core_busy_until, last_step_at + lat.min_step_sec)
        if scheduled_step_at is None or target < scheduled_step_at - 1e-9:
            scheduled_step_at = target
            schedule(target, _EV_CORE_STEP, None)

    core.set_urgent_callback(lambda: request_step(True))

    async def on_book_seen() -> None:
        """runner._on_book_notify: fast cancel, then the urgent check (before the cancel task runs)."""
        if lat.fast_cancel:
            ondo.step_rest_ms = 0.0  # a push-path cancel leaves now, not behind a step's REST calls
            core.fast_cancel()
        urgent = lat.urgent_wake and core.needs_urgent_step()
        if lat.fast_cancel:
            await asyncio.sleep(0)  # let the cancel task send at `now`
            ondo.step_rest_ms = 0.0
        request_step(urgent)
    schedule(t0, _EV_CORE_STEP, None)
    scheduled_step_at = t0
    next_tick = t0 + 1.0
    schedule(next_tick, _EV_CORE_STEP, "tick")

    def accumulate_interval(cur_t: float) -> None:
        nonlocal prev_t, exch_touch_sec, stale_le_0bp_sec, stale_lt_1bp_sec, last_basis_sample, med_b
        dt_sec = cur_t - prev_t
        if dt_sec <= 0 or prev_t >= t1:
            prev_t = cur_t
            return
        t_hi = min(cur_t, t1)
        dt_eff = t_hi - max(prev_t, t0)
        if dt_eff <= 0:
            prev_t = cur_t
            return
        eb = ondo.exch_book
        omid = eb.mid()
        top_l = lighter.top_at(prev_t)
        if omid is not None and eb.best_bid() is not None and eb.best_ask() is not None and eb.best_bid() < eb.best_ask():  # type: ignore[operator]
            if top_l is not None and prev_t - last_basis_sample >= 1.0:
                lmid_s = (top_l[0] + top_l[2]) / 2.0
                basis_hist.append((prev_t, (omid - lmid_s) / lmid_s * 1e4))
                last_basis_sample = prev_t
                while basis_hist and prev_t - basis_hist[0][0] > 3600.0:
                    basis_hist.popleft()
                med_b = sorted(x[1] for x in basis_hist)[len(basis_hist) // 2] if len(basis_hist) >= 60 else None
            bi = min(n_blk - 1, max(0, int((prev_t - t0) / 300.0)))
            blk_tot[bi] += 2.0 * dt_eff
            fair_exch: Optional[float] = None
            if top_l is not None and med_b is not None:
                lmid_s = (top_l[0] + top_l[2]) / 2.0
                fair_exch = lmid_s * (1.0 + med_b / 1e4)
            for req, qty_left in ondo.active_exch_orders():
                buy = req.side == "buy"
                sign = -1 if buy else 1
                same = eb.bids if buy else eb.asks
                touch = max(same) if buy else min(same)
                if (req.px >= touch - 1e-9) if buy else (req.px <= touch + 1e-9):
                    exch_touch_sec += dt_eff
                dist_o = max(0.0, sign * (req.px - omid) / omid * 1e4)
                notional = req.px * qty_left
                blk_q[bi] += dt_eff
                if dist_o <= 5.0 + 1e-9:
                    for k in _REWARD_KS:
                        blk_rew[k][bi] += notional * dt_eff * math.exp(-k * dist_o)
                if fair_exch is not None:
                    sf = sign * (req.px - fair_exch) / fair_exch * 1e4
                    if sf <= 0.0:
                        stale_le_0bp_sec += dt_eff
                    if sf < 1.0:
                        stale_lt_1bp_sec += dt_eff
        prev_t = cur_t

    while heap:
        ev_ts, _s, ev_kind, payload = heapq.heappop(heap)
        accumulate_interval(ev_ts)
        now = ev_ts

        if ev_kind == _EV_ONDO_BOOK:
            ts_e, bids, asks = payload[0], payload[1], payload[2]
            ondo.apply_exch_book(bids, asks, ts_e)
            seen_at = max(ts_e, payload[3]) if len(payload) > 3 else ts_e + lat.ondo_ws_ms / 1000.0
            schedule(seen_at, _EV_ONDO_BOOK_SEEN, payload)
        elif ev_kind == _EV_ONDO_BOOK_SEEN:
            if payload[0] >= last_seen_ondo_ts:  # recorded receive times can reorder frames
                last_seen_ondo_ts = payload[0]
                ondo.apply_seen_book(payload[1], payload[2], now)
                await on_book_seen()
        elif ev_kind == _EV_LIGHTER_BOOK:
            ts_e, bid, bsz, ask, asz = payload
            schedule(ts_e + lat.lighter_ws_ms / 1000.0, _EV_LIGHTER_BOOK_SEEN, (bid, bsz, ask, asz))
        elif ev_kind == _EV_LIGHTER_BOOK_SEEN:
            bid, bsz, ask, asz = payload
            lighter.apply_seen_book(bid, bsz, ask, asz, now)
            await on_book_seen()
        elif ev_kind == _EV_LIGHTER_ALIVE:
            if lighter.seen_book.ready:
                lighter.seen_book.alive_ts = max(lighter.seen_book.alive_ts, now)
        elif ev_kind == _EV_ONDO_ORDER_ACTIVATE:
            ondo.activate_order(payload)
        elif ev_kind == _EV_ONDO_CANCEL_ARRIVE:
            ondo.finish_cancel(payload)
            request_step(False)
        elif ev_kind == _EV_ONDO_TRADE:
            ts_e, px, notional, agg = payload
            ondo.on_exch_trade(ts_e, px, notional, agg)
        elif ev_kind == _EV_ONDO_FILL_PUSH:
            ondo.deliver_push(payload)
            if cfg["hedge"].get("direct_push_hedge"):
                schedule(now + lat.direct_hedge_dispatch_ms / 1000.0, _EV_DIRECT_HEDGE, None)
            request_step(True)
        elif ev_kind == _EV_DIRECT_HEDGE:
            # Yield one loop turn so Core._on_push's background _run_push_hedge task executes at `now`.
            ondo.step_rest_ms = 0.0
            await asyncio.sleep(0)
            ondo.step_rest_ms = 0.0
        elif ev_kind == _EV_LIGHTER_FILL_PUSH:
            lighter.deliver_push(payload)
            request_step(True)
        elif ev_kind == _EV_CORE_STEP:
            if payload == "tick":
                if now + 1.0 < t1:
                    schedule(now + 1.0, _EV_CORE_STEP, "tick")
                wake_pending = True
            if now < core_busy_until:
                schedule(core_busy_until, _EV_CORE_STEP, None)
                scheduled_step_at = core_busy_until
                continue
            if not urgent_pending and now < last_step_at + lat.min_step_sec - 1e-9:
                nxt = max(core_busy_until, last_step_at + lat.min_step_sec)
                schedule(nxt, _EV_CORE_STEP, None)
                scheduled_step_at = nxt
                continue
            if not wake_pending and not urgent_pending and payload != "tick":
                continue
            wake_pending = False
            urgent_pending = False
            scheduled_step_at = None
            ondo.step_rest_ms = 0.0
            ondo.in_step = True
            if lat.step_lag_quantiles_ms:
                max_lag_ms = max(0.0, float(cfg["quote"]["t_stale_book_sec"]) * 1000.0 - 500.0)
                ondo.step_rest_ms += min(max_lag_ms, _sample_quantile(lat.step_lag_quantiles_ms, rng))
            last_step_at = now
            try:
                await core.step()
            finally:
                ondo.in_step = False
            core_busy_until = now + ondo.step_rest_ms / 1000.0
            bad_quotes += _check_bad_seen_quotes(core, ondo, cfg["quote"], now)
            ondo.step_rest_ms = 0.0
            if ondo.on_place_check is not None:
                # Clear post-check after each step (unused outside tests)
                pass

    # Settle remaining in-flight fills / hedges at window end without opening new orders.
    now = max(now, t1) + 2.0
    ondo.step_rest_ms = 0.0
    ondo.in_step = False
    await core.close_tasks()
    # Flush REST fills from both venues and settle any pending hedge IOC.
    await core._pull_fills()
    await core._hedge_step_locked(core._hedge_target(), sync=True, force=True, **core._hedge_note())
    # If a hedge IOC was just dispatched in the flush step, advance past its settle time.
    if core.hedger.has_unknown:
        now += (lat.lighter_send_ack_ms + lat.lighter_taker_ms + lat.lighter_ws_ms) / 1000.0 + 1.5
        await core._hedge_step_locked(core._hedge_target(), sync=True, force=True, **core._hedge_note())

    end_omid = ondo.exch_book.mid() or (lighter.top_at(t1)[0] + lighter.top_at(t1)[2]) / 2.0  # type: ignore[index]
    top_end = lighter.top_at(t1)
    end_lmid = (top_end[0] + top_end[2]) / 2.0 if top_end else end_omid

    booked_ondo = ledger.inventory(market, ondo.name)
    booked_lighter = ledger.inventory(hmarket, lighter.name)
    ledger_cash = seed_cash
    ledger_fees = 0.0
    for ev in ledger.events("fill"):
        amt = float(ev["px"]) * float(ev["qty"])
        ledger_cash += -amt if ev["side"] == "buy" else amt
        ledger_fees += float(ev.get("fee") or 0.0)
    ledger_pnl = ledger_cash + booked_ondo * end_omid + booked_lighter * end_lmid - ledger_fees
    venue_pnl = (ondo.exch_cash + ondo.exch_pos * end_omid - ondo.total_fees
                 + lighter.exch_cash + lighter.exch_pos * end_lmid - lighter.total_fees)
    reconcile_err = abs(ledger_pnl - venue_pnl)

    # Compute latency chain & FIFO implementation shortfall from the ledger.
    evs = ledger.events()
    ondo_fills_ev = [e for e in evs if e["kind"] == "fill" and e["venue"] == ondo.name]
    pushes = {e["push_fill_id"]: e for e in evs if e["kind"] == "fill_push"}
    hedges_by_coid: Dict[str, Dict[str, Any]] = {}
    for e in evs:
        if e["venue"] == lighter.name and e.get("coid") and "-hedge-" in e["coid"]:
            c = e["coid"]
            if e["kind"] == "intent" and e.get("action") == "place":
                hedges_by_coid[c] = dict(intent=e["ts"], mid=e["mid"], fills=[])
            elif c in hedges_by_coid:
                if e["kind"] == "fill":
                    hedges_by_coid[c]["fills"].append(e)

    pending_p = sorted(
        [e for e in ondo_fills_ev if e["fill_id"] in pushes],
        key=lambda e: pushes[e["fill_id"]]["ts"],
    )
    lat_int_push: List[float] = []
    lat_tot: List[float] = []
    pi = 0
    for h_ev in sorted(hedges_by_coid.values(), key=lambda x: x["intent"]):
        trig = []
        while pi < len(pending_p) and pushes[pending_p[pi]["fill_id"]]["ts"] <= h_ev["intent"] + 1e-12:
            trig.append(pending_p[pi])
            pi += 1
        if not trig or not h_ev["fills"]:
            continue
        last_o = trig[-1]
        t_lf = min(f["ts"] for f in h_ev["fills"])
        lat_int_push.append(h_ev["intent"] - pushes[last_o["fill_id"]]["ts"])
        lat_tot.append(t_lf - last_o["ts"])

    alloc: Dict[int, List[Tuple[float, float, float]]] = defaultdict(list)
    lots: Deque[List[Any]] = deque()
    for e in sorted([e for e in evs if e["kind"] == "fill"], key=lambda x: (x["ts"], x["seq"])):
        sg = 1.0 if e["side"] == "buy" else -1.0
        rem = float(e["qty"])
        if e["venue"] == ondo.name:
            while rem > 1e-12 and lots and lots[0][0] * sg < 0:
                take = min(rem, abs(lots[0][0]))
                rem -= take
                lots[0][0] += sg * take
                if abs(lots[0][0]) < 1e-12:
                    lots.popleft()
            if rem > 1e-12:
                lots.append([sg * rem, e["seq"]])
        elif e["venue"] == lighter.name and e.get("coid") in hedges_by_coid:
            m_send = float(hedges_by_coid[e["coid"]]["mid"])
            while rem > 1e-12 and lots and lots[0][0] * sg < 0:
                take = min(rem, abs(lots[0][0]))
                alloc[lots[0][1]].append((take, float(e["px"]), m_send))
                rem -= take
                lots[0][0] += sg * take
                if abs(lots[0][0]) < 1e-12:
                    lots.popleft()

    bs_samples = [
        (p["ondo_mid"] / p["hedge_mid"] - 1.0)
        for p in pushes.values()
        if p.get("ondo_mid") and p.get("hedge_mid")
    ]
    basis_med = sorted(bs_samples)[len(bs_samples) // 2] if bs_samples else 0.0
    is_fills: List[Dict[str, float]] = []
    for e in ondo_fills_ev:
        p = pushes.get(e["fill_id"])
        a = alloc.get(e["seq"])
        if not (p and a) or abs(sum(x[0] for x in a) - e["qty"]) > 1e-9:
            continue
        top_o = lighter.top_at(e["ts"])
        m0 = (top_o[0] + top_o[2]) / 2.0 if top_o else float(p["hedge_mid"])
        s_dir = 1.0 if e["side"] == "buy" else -1.0
        px = float(e["px"])
        qty = float(e["qty"])
        w = [x[0] / qty for x in a]
        m_send = sum(wi * x[2] for wi, x in zip(w, a))
        px_l = sum(wi * x[1] for wi, x in zip(w, a))
        row = {
            "edge": s_dir * (m0 * (1.0 + basis_med) - px) / px * 1e4,
            "basis": -s_dir * m0 * basis_med / px * 1e4,
            "latency": s_dir * (m_send - m0) / px * 1e4,
            "execution": s_dir * (px_l - m_send) / px * 1e4,
            "fee": -float(e.get("fee") or 0.0) / qty / px * 1e4,
            "w": px * qty,
        }
        row["total"] = row["edge"] + row["basis"] + row["latency"] + row["execution"] + row["fee"]
        is_fills.append(row)

    ondo_notional = sum(float(e["px"]) * float(e["qty"]) for e in ondo_fills_ev)
    cost_per_10k = (-ledger_pnl / (ondo_notional / 10_000.0)) if ondo_notional > 0 else 0.0
    intents = [e for e in evs if e["kind"] == "intent" and e["venue"] == ondo.name]
    places = sum(1 for e in intents if e.get("action") == "place")
    cancels = sum(1 for e in intents if e.get("action") == "cancel")
    risk_l2_plus = sum(
        1 for e in evs if e["kind"] == "risk_level" and e.get("active") and e.get("level") in ("L2", "L3", "HALT")
    )

    return TickReplayReport(
        name=name,
        t_start=t0,
        t_end=t1,
        fills=len(ondo_fills_ev),
        hedges=len(hedges_by_coid),
        ondo_notional=ondo_notional,
        net_pnl=ledger_pnl,
        cost_per_10k=cost_per_10k,
        bad_quotes=bad_quotes,
        exch_touch_sec=exch_touch_sec,
        stale_le_0bp_sec=stale_le_0bp_sec,
        stale_lt_1bp_sec=stale_lt_1bp_sec,
        quoted_sec=sum(blk_q),
        total_side_sec=sum(blk_tot),
        places=places,
        cancels=cancels,
        block_tot=blk_tot,
        block_q=blk_q,
        block_rew=blk_rew,
        is_fills=is_fills,
        lat_int_push=lat_int_push,
        lat_tot=lat_tot,
        booked_ondo=booked_ondo,
        venue_ondo=ondo.exch_pos,
        booked_lighter=booked_lighter,
        venue_lighter=lighter.exch_pos,
        ledger_pnl=ledger_pnl,
        venue_pnl=venue_pnl,
        reconcile_err=reconcile_err,
        risk_l2_plus=risk_l2_plus,
    )
