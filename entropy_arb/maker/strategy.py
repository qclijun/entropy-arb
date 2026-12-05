"""Strategy: a pure function from a market snapshot to desired quotes (no I/O).

Weekend quoting rules, spec section 5:
- mid is the touch of *other* participants (our orders removed); a stale or
  crossed book quotes nothing (the lifecycle then cancels all); a one-sided
  book places and reprices nothing, leaving the other side's order as it is.
- each side rests at the farther of mid -/+ d_target and one tick behind the
  touch, at most d_cap from mid, with at least ahead_depth_min of others'
  notional strictly better; otherwise that side is not quoted.
- size is size_usd in base units; the adding side is shrunk so the booked
  position plus its remaining quantity stays within pos_cap_usd, valued at the
  order's own price so a resting order's size does not churn with mid.
- a live order inside [d_min, d_max] that kept its position is left alone. One
  that became the touch is dropped at once (it would set the mid); one that only
  drifted out (too little ahead, beyond d_cap) rests out `t_min_rest_sec` first,
  so quotes do not flicker. A valid order outside the band stays if no valid new
  price exists.
- Lighter guard (`guard_cancel_bps` set): the hedge venue leads, so `fair` (its
  mid moved by the rolling basis) is where the passive book is about to go. A
  live order fewer than `guard_cancel_bps` on the safe side of fair is dropped at
  once; a new one needs `guard_place_bps` (the gap is the hysteresis). No fair
  price, no quotes.
- inventory skew (`skew_bps`, default 0): with r = position value / pos_cap_usd
  clamped to [-1, 1], the buy side targets d_target + skew * r and the sell side
  d_target - skew * r (short: buy closer, sell farther), clamped to [d_min, d_max];
  each side's keep band [d_min, d_max] shifts with it and is clipped to the same
  range, so a resting order follows the skew only after a fill moves r.

Monday unwind, spec 6.2 (`decide_unwind`): one reduce-only post-only order for
the whole booked position on the reducing side, joining others' best price
there; the depth-ahead and mid rules do not apply. Debounce is the lifecycle's.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Dict, Mapping, Optional, Tuple

from entropy_arb.book import OrderBook, floor_step
from entropy_arb.maker.batch_view import BatchView
from entropy_arb.maker.venue import MarketMeta

_EPS = 1e-9


@dataclass(frozen=True)
class Quote:
    px: float
    qty: float  # desired resting (remaining) quantity
    reduce_only: bool = False
    is_reducing: bool = False  # local metadata: quote only closes existing position
    open_qty: Optional[float] = None  # opening portion when mixed with close_qty
    placed_at: Optional[float] = field(default=None, compare=False)  # resting orders: sent at


@dataclass(frozen=True)
class Desired:
    bid: Optional[Quote] = None
    ask: Optional[Quote] = None
    # why a side is empty ("buy"/"sell" -> reason), logged with the cancel it causes
    why: Mapping[str, str] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class Snapshot:
    book: OrderBook      # venue book, our own orders included
    meta: MarketMeta
    now: float
    position: float      # passive-venue net position booked from REST, base units
    resting: Desired = field(default_factory=Desired)  # our live orders: price, remaining
    chain_remaining: Optional[Mapping[str, float]] = None
    batch_view: Optional[BatchView] = None
    hedge_book: Optional[OrderBook] = None
    hedge_meta: Optional[MarketMeta] = None
    risk_level: int = 0
    daily_budget_left: Optional[float] = None
    campaign_budget_left: Optional[float] = None
    boost_window_open: Optional[bool] = None
    valuation_known: bool = True
    fair: Optional[float] = None  # hedge-venue mid on the passive venue's level


def _others(levels: Dict[float, float], ours: Optional[Quote]) -> Dict[float, float]:
    out = dict(levels)
    if ours and ours.px in out:
        left = out[ours.px] - ours.qty
        if left > _EPS:
            out[ours.px] = left
        else:
            del out[ours.px]
    return out


def effective_ahead_depth(cfg: Mapping[str, Any], meta: MarketMeta) -> float:
    """Effective ahead-depth floor: max of configured minimum and venue impact depth."""
    return max(float(cfg["ahead_depth_min_usd"]), meta.impact_quote_size)


def _feasible_fair_px(
    buy: bool,
    same: Dict[float, float],
    mid: float,
    fair: float,
    meta: MarketMeta,
    cfg: Mapping[str, Any],
    guard: bool,
) -> Optional[float]:
    """Price closest to `fair * (1 +/- d_target)` inside the reward-valid and guard-safe range."""
    sign = -1 if buy else 1
    touch = max(same) if buy else min(same)
    ahead_min = effective_ahead_depth(cfg, meta)
    if ahead_min <= _EPS:
        near_bound = meta.round_px(touch + sign * meta.price_tick, up=not buy)
    else:
        cum = 0.0
        p_wall: Optional[float] = None
        for p, q in sorted(same.items(), reverse=buy):
            cum += p * q
            if cum >= ahead_min - _EPS:
                p_wall = p
                break
        if p_wall is None:
            return None
        near_bound = meta.round_px(p_wall + sign * meta.price_tick, up=not buy)
    far_bound = meta.round_px(mid * (1 + sign * cfg["d_cap_bps"] / 1e4), up=buy)
    if guard:
        guard_need = float(cfg.get("guard_place_bps", 0.0))
        guard_bound = meta.round_px(fair * (1 + sign * guard_need / 1e4), up=not buy)
    else:
        guard_bound = near_bound
    if buy:
        hi = min(near_bound, guard_bound)
        lo = far_bound
    else:
        lo = max(near_bound, guard_bound)
        hi = far_bound
    if lo > hi + _EPS:
        return None
    target = meta.round_px(fair * (1 + sign * cfg["d_target_bps"] / 1e4), up=not buy)
    return round(min(hi, max(lo, target)), 10)


def _side(buy: bool, same: Dict[float, float], mid: float,
          meta: MarketMeta, cfg: Mapping[str, Any], position: float,
          live: Optional[Quote], now: float = 0.0,
          fair: Optional[float] = None) -> Tuple[Optional[Quote], str]:
    """(quote, '') or (None, why the side is empty)."""
    sign = -1 if buy else 1               # direction away from mid
    touch = max(same) if buy else min(same)
    guard = cfg.get("guard_cancel_bps") is not None
    fair_center = bool(cfg.get("fair_center", False))
    if (guard or fair_center) and not fair:
        return None, "no_fair"

    def safe(px: float, need_bps: float) -> bool:  # far enough on our side of the hedge price
        return not guard or sign * (px - fair) / fair * 1e4 >= need_bps - _EPS  # type: ignore[operator]

    def behind(px: float) -> bool:
        return px < touch if buy else px > touch

    def dist(px: float) -> float:
        return sign * (px - mid) / mid * 1e4

    def anchor_dist(px: float) -> float:
        if fair_center and fair:
            return sign * (px - fair) / fair * 1e4
        return dist(px)

    def valid(px: float) -> bool:
        ahead = sum(p * q for p, q in same.items() if (p > px if buy else p < px))
        return behind(px) and ahead >= effective_ahead_depth(cfg, meta) - _EPS and dist(px) <= cfg["d_cap_bps"] + _EPS

    if live is not None and not safe(live.px, cfg.get("guard_cancel_bps", 0.0)):
        return None, "guard"  # the hedge venue is already at our price: about to be picked off
    if live is not None and not valid(live.px):
        young = live.placed_at is not None \
            and now - live.placed_at < cfg.get("t_min_rest_sec", 0.0)
        if not behind(live.px):
            return None, "touch"
        if not young:
            return None, "rested_out"
        px = live.px  # drifted out of band or depth: rest the minimum before cancelling
    elif live is not None and cfg["d_min_bps"] - _EPS <= anchor_dist(live.px) <= cfg["d_max_bps"] + _EPS:
        px = live.px
    else:
        if fair_center:
            assert fair is not None
            cand = _feasible_fair_px(buy, same, mid, fair, meta, cfg, guard)
        else:
            by_d = meta.round_px(mid * (1 + sign * cfg["d_target_bps"] / 1e4), up=not buy)
            by_touch = touch + sign * meta.price_tick
            cand = round(min(by_d, by_touch) if buy else max(by_d, by_touch), 10)
        if cand is None or not (valid(cand) and safe(cand, cfg.get("guard_place_bps", 0.0))):
            if live is None:
                return None, "no_valid_price"
            px = live.px  # out of band, but still valid: keep it rather than cancel early
        else:
            px = cand
    headroom = cfg["pos_cap_usd"] / px - (position if buy else -position)
    qty = floor_step(min(cfg["size_usd"] / px, headroom), meta.qty_step)
    if qty <= 0 or qty * px < meta.min_notional:
        return None, "size"
    return Quote(px, qty), ""


def skewed(cfg: Mapping[str, Any], buy: bool, position: float, mid: float) -> Mapping[str, Any]:
    """cfg with this side's d_target and keep band moved by the inventory skew."""
    skew = float(cfg.get("skew_bps", 0.0))
    if skew <= 0.0 or cfg["pos_cap_usd"] <= 0.0:
        return cfg
    r = max(-1.0, min(1.0, position * mid / cfg["pos_cap_usd"]))
    shift = skew * r if buy else -skew * r
    lo_b, hi_b, tgt = cfg["d_min_bps"], cfg["d_max_bps"], cfg["d_target_bps"]
    return {**cfg, "d_target_bps": max(lo_b, min(hi_b, tgt + shift)),
            "d_min_bps": max(lo_b, min(hi_b, lo_b + shift)),
            "d_max_bps": max(lo_b, min(hi_b, hi_b + shift))}


def book_stale(book: OrderBook, now: float, cfg: Mapping[str, Any]) -> bool:
    return not book.ready or now - book.alive_ts > cfg["t_stale_book_sec"]


def decide(snap: Snapshot, cfg: Mapping[str, Any]) -> Desired:
    book = snap.book
    if book_stale(book, snap.now, cfg):
        return Desired(why=_both("stale_book"))
    rest = snap.resting
    bids, asks = _others(book.bids, rest.bid), _others(book.asks, rest.ask)
    if not bids or not asks:  # no mid: keep the side that still has a book, place nothing
        return Desired(bid=rest.bid if bids else None, ask=rest.ask if asks else None,
                       why=_both("one_sided_book"))
    if max(bids) >= min(asks):
        return Desired(why=_both("crossed_book"))
    mid = (max(bids) + min(asks)) / 2
    bid, why_bid = _side(True, bids, mid, snap.meta, skewed(cfg, True, snap.position, mid),
                         snap.position, rest.bid, snap.now, snap.fair)
    ask, why_ask = _side(False, asks, mid, snap.meta, skewed(cfg, False, snap.position, mid),
                         snap.position, rest.ask, snap.now, snap.fair)
    return Desired(bid=bid, ask=ask, why={"buy": why_bid, "sell": why_ask})


def _both(reason: str) -> Dict[str, str]:
    return {"buy": reason, "sell": reason}


def decide_unwind(snap: Snapshot, cfg: Mapping[str, Any]) -> Desired:
    book, buy = snap.book, snap.position < 0
    if book_stale(book, snap.now, cfg):
        return Desired()
    live = snap.resting.bid if buy else snap.resting.ask
    same = _others(book.bids if buy else book.asks, live)
    if not same:  # nothing to join: leave our order as it is (a re-place stays reduce-only)
        held = replace(live, reduce_only=True) if live else None
        return Desired(bid=held) if buy else Desired(ask=held)
    px = max(same) if buy else min(same)
    qty = floor_step(abs(snap.position), snap.meta.qty_step)
    if qty * px < snap.meta.min_notional:
        return Desired()
    q = Quote(px, qty, reduce_only=True)
    return Desired(bid=q) if buy else Desired(ask=q)
