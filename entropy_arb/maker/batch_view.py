"""Pure trading-batch view derivation and sequence-anchored replay (ticket 02).

Derives the single open batch from append-only ledger fill/funding/intent events
sorted strictly by venue timestamp and fill_id (never write order), without
persisting batch events to the ledger.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.venue import LOST, TERMINAL

TERMINAL_STATES: FrozenSet[str] = frozenset(TERMINAL) | {LOST}


@dataclass(frozen=True)
class OrderState:
    """Snapshot of open/in-flight orders and hedge residual for exit evaluation."""

    passive_orders: Mapping[str, str] = field(default_factory=dict)
    open_chain_sides: FrozenSet[str] = frozenset()
    passive_unconfirmed: bool = False
    passive_unwind_inflight: bool = False
    hedge_inflight: bool = False
    hedge_position: float = 0.0
    hedge_min_qty: float = 0.01


@dataclass(frozen=True)
class BatchView:
    """Current open batch derived from ledger fills and current order state."""

    side: Optional[str]
    base_qty: float
    signed_base_qty: float
    economic_qty: float
    first_fill_ts: Optional[float]
    batch_id: Optional[str]
    passive_fees: float
    hedge_fees: float
    fees: float
    funding: float
    waiting_exit_buy: bool
    waiting_exit_sell: bool
    anchor_seq: int = 0
    anchor_key: Optional[Tuple[float, str]] = None
    last_batch_side: Optional[str] = None

    def waiting_exit(self, side: str) -> bool:
        """Return whether `side` is still waiting for batch exit completion."""
        if side == "buy":
            return self.waiting_exit_buy
        if side == "sell":
            return self.waiting_exit_sell
        raise ValueError(f"unknown side {side!r}")


def _fill_sort_key(ev: Mapping[str, Any]) -> Tuple[float, str]:
    fid = ev.get("fill_id") or f"reconcile:{ev.get('seq', '')}"
    return (float(ev["ts"]), str(fid))


def _partition_events(
    events: Sequence[Mapping[str, Any]],
    since_seq: int,
    passive_venue: str,
    hedge_venue: str,
    passive_market: Optional[str],
    hedge_market: Optional[str],
    extra_intents: Sequence[Mapping[str, Any]],
) -> Tuple[List[Mapping[str, Any]], List[Mapping[str, Any]], List[Mapping[str, Any]], Dict[str, str]]:
    passive_fills: List[Mapping[str, Any]] = []
    hedge_fills: List[Mapping[str, Any]] = []
    fundings: List[Mapping[str, Any]] = []
    intent_batch: Dict[str, str] = {}

    for ev in extra_intents:
        if ev.get("venue", hedge_venue) == hedge_venue and ev.get("batch_id") and ev.get("coid"):
            intent_batch[str(ev["coid"])] = str(ev["batch_id"])

    for ev in events:
        if since_seq > 0 and "seq" in ev and int(ev["seq"]) <= since_seq:
            continue
        kind = ev.get("kind", "fill")
        venue = ev.get("venue", passive_venue)
        market = ev.get("market")
        if kind in ("fill", "reconcile_adjust"):
            if venue == passive_venue and (passive_market is None or market == passive_market):
                passive_fills.append(ev)
            elif venue == hedge_venue and (hedge_market is None or market == hedge_market):
                hedge_fills.append(ev)
        elif kind == "funding":
            on_passive = venue == passive_venue and (passive_market is None or market == passive_market)
            on_hedge = venue == hedge_venue and (hedge_market is None or market == hedge_market)
            if on_passive or on_hedge:
                fundings.append(ev)
        elif kind == "intent" and venue == hedge_venue and ev.get("action") == "place":
            if ev.get("batch_id") and ev.get("coid"):
                intent_batch[str(ev["coid"])] = str(ev["batch_id"])

    passive_fills.sort(key=_fill_sort_key)
    return passive_fills, hedge_fills, fundings, intent_batch


def _eval_waiting_exit(
    net: float,
    last_batch_side: Optional[str],
    orders: OrderState,
    qty_tol: float,
) -> Tuple[bool, bool]:
    non_terminal = {s for s, st in orders.passive_orders.items() if st not in TERMINAL_STATES}
    cond1_flat = abs(net) <= qty_tol
    if not cond1_flat:
        return (net > 0, net < 0)

    cond2_all_terminal = not non_terminal
    cond3_no_inflight = (
        not orders.passive_unconfirmed
        and not orders.passive_unwind_inflight
        and not orders.hedge_inflight
    )
    cond4_hedge_small = abs(orders.hedge_position) < orders.hedge_min_qty
    exited = cond1_flat and cond2_all_terminal and cond3_no_inflight and cond4_hedge_small

    candidates = set(orders.open_chain_sides)
    if last_batch_side is not None and not exited:
        candidates.add(last_batch_side)

    return ("buy" in candidates and not exited, "sell" in candidates and not exited)


def derive_batch_view(
    fills: Sequence[Mapping[str, Any]],
    orders: OrderState,
    *,
    since_seq: int = 0,
    passive_venue: str = "arcus",
    hedge_venue: str = "lighter-rh",
    passive_market: Optional[str] = None,
    hedge_market: Optional[str] = None,
    multiplier: float = 1.0,
    qty_tol: float = 1e-9,
    hedge_intents: Sequence[Mapping[str, Any]] = (),
) -> BatchView:
    """Purely derive the single open batch from fills, funding, intents, and order state."""
    passive_fills, hedge_fills, fundings, intent_batch = _partition_events(
        fills, since_seq, passive_venue, hedge_venue, passive_market, hedge_market, hedge_intents,
    )

    net = 0.0
    first_fill_ts: Optional[float] = None
    batch_id: Optional[str] = None
    passive_fees = 0.0
    last_batch_side: Optional[str] = None
    flat_boundary: Optional[Tuple[int, Tuple[float, str]]] = None

    for idx, ev in enumerate(passive_fills, start=1):
        side = str(ev["side"])
        qty = float(ev["qty"])
        ts = float(ev["ts"])
        fee = float(ev.get("fee", 0.0))
        signed = qty if side == "buy" else -qty
        ev_batch = ev.get("batch_id") or ev.get("coid")

        if abs(net) <= qty_tol:
            net = signed
            first_fill_ts = ts
            batch_id = str(ev_batch) if ev_batch is not None else None
            passive_fees = fee
            last_batch_side = side
        elif (net > 0 and signed > 0) or (net < 0 and signed < 0):
            net += signed
            passive_fees += fee
        else:
            new_net = net + signed
            if abs(new_net) <= qty_tol:
                net = 0.0
                first_fill_ts = None
                batch_id = None
                passive_fees = 0.0
                flat_boundary = (idx, _fill_sort_key(ev))
            elif (net > 0 and new_net > 0) or (net < 0 and new_net < 0):
                net = new_net
                passive_fees += fee
            else:
                # Single fill crosses zero: split fee proportionally between closed and new batch.
                open_qty = abs(new_net)
                open_fee = fee * (open_qty / qty) if qty > 0 else 0.0
                net = new_net
                first_fill_ts = ts
                batch_id = str(ev_batch) if ev_batch is not None else None
                passive_fees = open_fee
                last_batch_side = side

    if abs(net) <= qty_tol:
        net = 0.0
        first_fill_ts = None
        batch_id = None
        passive_fees = 0.0

    # Advance anchor only once a subsequent batch has started strictly after the closed batch's seqs,
    # keeping the most recent closed batch inside incremental delta while flat so exit state matches.
    anchor_seq = since_seq
    anchor_key: Optional[Tuple[float, str]] = None
    if flat_boundary is not None:
        split_idx, candidate_key = flat_boundary
        closed_seqs = [int(e["seq"]) for e in passive_fills[:split_idx] if "seq" in e]
        open_seqs = [int(e["seq"]) for e in passive_fills[split_idx:] if "seq" in e]
        if closed_seqs and open_seqs and max(closed_seqs) < min(open_seqs):
            anchor_seq = max(closed_seqs)
            anchor_key = candidate_key

    hedge_fees = 0.0
    funding_sum = 0.0
    if net != 0.0 and first_fill_ts is not None:
        for hf in hedge_fills:
            hf_batch = hf.get("batch_id") or intent_batch.get(str(hf.get("coid", "")))
            if hf_batch is not None:
                if str(hf_batch) == batch_id:
                    hedge_fees += float(hf.get("fee", 0.0))
            elif float(hf["ts"]) >= first_fill_ts:
                hedge_fees += float(hf.get("fee", 0.0))
        for fe in fundings:
            if float(fe["ts"]) >= first_fill_ts:
                funding_sum += float(fe.get("amount", 0.0))

    wait_buy, wait_sell = _eval_waiting_exit(net, last_batch_side, orders, qty_tol)
    open_side = "buy" if net > 0 else ("sell" if net < 0 else None)
    return BatchView(
        side=open_side,
        base_qty=abs(net),
        signed_base_qty=net,
        economic_qty=net * multiplier,
        first_fill_ts=first_fill_ts,
        batch_id=batch_id,
        passive_fees=passive_fees,
        hedge_fees=hedge_fees,
        fees=passive_fees + hedge_fees,
        funding=funding_sum,
        waiting_exit_buy=wait_buy,
        waiting_exit_sell=wait_sell,
        anchor_seq=anchor_seq,
        anchor_key=anchor_key,
        last_batch_side=last_batch_side,
    )


def batch_views_match(a: BatchView, b: BatchView, tol: float = 1e-9) -> bool:
    """Compare semantic batch state (ignoring anchor metadata)."""
    if (a.side, a.first_fill_ts, a.batch_id, a.waiting_exit_buy, a.waiting_exit_sell) != (
        b.side, b.first_fill_ts, b.batch_id, b.waiting_exit_buy, b.waiting_exit_sell
    ):
        return False
    return all(
        abs(x - y) <= tol
        for x, y in (
            (a.base_qty, b.base_qty),
            (a.signed_base_qty, b.signed_base_qty),
            (a.economic_qty, b.economic_qty),
            (a.passive_fees, b.passive_fees),
            (a.hedge_fees, b.hedge_fees),
            (a.fees, b.fees),
            (a.funding, b.funding),
        )
    )


class BatchViewTracker:
    """Incremental anchor-based batch view derivation with rollback and periodic full check."""

    def __init__(
        self,
        ledger: Ledger,
        market: str,
        passive_venue: str,
        hedge_venue: str,
        hedge_market: str,
        clock: Callable[[], float],
        *,
        multiplier: float = 1.0,
        qty_tol: float = 1e-9,
        verify_every: int = 10,
    ) -> None:
        self.ledger = ledger
        self.market = market
        self.passive_venue = passive_venue
        self.hedge_venue = hedge_venue
        self.hedge_market = hedge_market
        self.clock = clock
        self.multiplier = multiplier
        self.qty_tol = qty_tol
        self.verify_every = verify_every
        self.anchor_seq = 0
        self.anchor_key: Optional[Tuple[float, str]] = None
        self.view: Optional[BatchView] = None
        self._rounds = 0
        self._hedge_intents: Dict[str, Dict[str, Any]] = {}

    def _derive(self, events: Sequence[Mapping[str, Any]], orders: OrderState,
                since_seq: int, hedge_intents: Sequence[Mapping[str, Any]] = ()) -> BatchView:
        return derive_batch_view(
            events, orders, since_seq=since_seq,
            passive_venue=self.passive_venue, hedge_venue=self.hedge_venue,
            passive_market=self.market, hedge_market=self.hedge_market,
            multiplier=self.multiplier, qty_tol=self.qty_tol,
            hedge_intents=hedge_intents,
        )

    def _full_replay(self, orders: OrderState) -> BatchView:
        all_events = self.ledger.events(since_seq=0)
        self._absorb_intents(all_events, reset=True)
        return self._derive(all_events, orders, since_seq=0)

    def _find_backfill_before_anchor(self, delta: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
        assert self.anchor_key is not None
        for ev in delta:
            if ev.get("venue") != self.passive_venue or ev.get("market") != self.market:
                continue
            kind = ev.get("kind")
            if kind in ("fill", "reconcile_adjust") and _fill_sort_key(ev) <= self.anchor_key:
                return ev
            if kind == "funding" and float(ev["ts"]) <= self.anchor_key[0]:
                return ev
        return None

    def _absorb_intents(self, events: Sequence[Mapping[str, Any]], reset: bool = False) -> None:
        if reset:
            self._hedge_intents.clear()
        for ev in events:
            if ev.get("kind") == "intent" and ev.get("venue") == self.hedge_venue \
                    and ev.get("action") == "place" and ev.get("coid"):
                self._hedge_intents[str(ev["coid"])] = dict(ev)

    def with_order_state(self, orders: OrderState) -> BatchView:
        """Re-evaluate exit flags on the current cached view without replaying SQLite."""
        assert self.view is not None
        wait_buy, wait_sell = _eval_waiting_exit(
            self.view.signed_base_qty, self.view.last_batch_side, orders, self.qty_tol,
        )
        self.view = replace(self.view, waiting_exit_buy=wait_buy, waiting_exit_sell=wait_sell)
        return self.view

    def refresh(self, orders: OrderState) -> Tuple[BatchView, bool]:
        """Recompute BatchView incrementally; return `(view, full_check_mismatch)`."""
        self._rounds += 1
        delta = self.ledger.events(since_seq=self.anchor_seq)
        self._absorb_intents(delta)

        if self.anchor_seq > 0 and self.anchor_key is not None:
            trigger = self._find_backfill_before_anchor(delta)
            if trigger is not None:
                view = self._full_replay(orders)
                self.ledger.append(
                    "anchor_rollback", ts=self.clock(), market=self.market,
                    venue=self.passive_venue, old_anchor_seq=self.anchor_seq,
                    new_anchor_seq=view.anchor_seq,
                    trigger_fill_id=trigger.get("fill_id"), trigger_ts=float(trigger["ts"]),
                )
                self.anchor_seq, self.anchor_key, self.view = view.anchor_seq, view.anchor_key, view
                return view, False

        view = self._derive(
            delta, orders, since_seq=self.anchor_seq,
            hedge_intents=list(self._hedge_intents.values()),
        )

        if self.verify_every > 0 and self._rounds % self.verify_every == 0:
            full_view = self._full_replay(orders)
            if not batch_views_match(view, full_view):
                self.ledger.append(
                    "batch_view_mismatch", ts=self.clock(), market=self.market,
                    venue=self.passive_venue, anchor_seq=self.anchor_seq,
                    inc_qty=view.signed_base_qty, full_qty=full_view.signed_base_qty,
                    inc_first_ts=view.first_fill_ts, full_first_ts=full_view.first_fill_ts,
                )
                self.anchor_seq, self.anchor_key, self.view = (
                    full_view.anchor_seq, full_view.anchor_key, full_view,
                )
                return full_view, True

        if view.anchor_seq > self.anchor_seq:
            self.anchor_seq = view.anchor_seq
            self.anchor_key = view.anchor_key
        self.view = view
        return view, False
