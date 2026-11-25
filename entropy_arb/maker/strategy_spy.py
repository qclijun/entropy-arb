"""SPY strategy (tickets 01/03): pure two-sided close/open split, four-fill wear & budget reservation."""
from __future__ import annotations

import math
from typing import Any, Mapping, Optional, Tuple

from entropy_arb.book import OrderBook, floor_step
from entropy_arb.maker.risk import L0, L1
from entropy_arb.maker.strategy import Desired, Quote, Snapshot, _others, book_stale

_EPS = 1e-9
_REQ_FEES = ("arcus_maker_fee_bps", "arcus_taker_fee_bps", "rh_taker_fee_bps")
# sampled values (spy-maker.params.yaml); any missing or non-positive one blocks opening
SAMPLED_PARAMS = ("max_opening_wear_usd", "max_batch_hold_sec", "min_reprice_bps",
                  "t_min_rest_sec", "vol_1m_bps", "basis_dev_bps")


def _finite(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _multipliers(cfg: Mapping[str, Any]) -> Optional[Tuple[float, float]]:
    m_a = _finite(cfg.get("passive_multiplier", 1.0))
    m_l = _finite(cfg.get("hedge_multiplier", 1.0))
    if m_a is None or m_l is None or m_a <= 0 or m_l <= 0:
        return None
    return m_a, m_l


def _vwap(levels: Mapping[float, float], qty: float, *, descending: bool) -> Optional[float]:
    """Volume-weighted average price for `qty` base units; None when depth is short."""
    if qty <= 0:
        return None
    left, cost = qty, 0.0
    for px in sorted(levels, reverse=descending):
        avail = float(levels[px])
        if avail <= 0:
            continue
        take = min(left, avail)
        cost += take * float(px)
        left -= take
        if left <= 1e-12:
            return cost / qty
    return None


def estimate_opening_wear_usd(
    side: str,
    qty: float,
    maker_px: float,
    other_passive_bids: Mapping[float, float],
    other_passive_asks: Mapping[float, float],
    hedge_book: Optional[OrderBook],
    cfg: Mapping[str, Any],
) -> Optional[float]:
    """Conservative 4-fill wear estimate (05-decide-quote-entry-exit); None if UNKNOWN."""
    if qty <= 0 or maker_px <= 0 or hedge_book is None or not hedge_book.ready:
        return None
    if not hedge_book.bids or not hedge_book.asks or max(hedge_book.bids) >= min(hedge_book.asks):
        return None
    fee_vals = [_finite(cfg.get(k)) for k in _REQ_FEES]
    if any(v is None for v in fee_vals):
        return None
    a_maker_bps, a_taker_bps, rh_taker_bps = fee_vals[0], fee_vals[1], fee_vals[2]
    assert a_maker_bps is not None and a_taker_bps is not None and rh_taker_bps is not None
    extra_cost = _finite(cfg.get("extra_cost_usd", 0.0))
    if extra_cost is None or extra_cost < 0:
        return None
    mults = _multipliers(cfg)
    if mults is None:
        return None
    m_a, m_l = mults

    q_rh = qty * m_a / m_l
    if side == "buy":
        d = 1.0
        a_exit = _vwap(other_passive_bids, qty, descending=True)
        rh_hedge = _vwap(hedge_book.bids, q_rh, descending=True)
        rh_exit = _vwap(hedge_book.asks, q_rh, descending=False)
    elif side == "sell":
        d = -1.0
        a_exit = _vwap(other_passive_asks, qty, descending=False)
        rh_hedge = _vwap(hedge_book.asks, q_rh, descending=False)
        rh_exit = _vwap(hedge_book.bids, q_rh, descending=True)
    else:
        return None

    if a_exit is None or rh_hedge is None or rh_exit is None:
        return None
    fees = (
        qty * m_a * (maker_px * a_maker_bps + a_exit * a_taker_bps) / 1e4
        + q_rh * m_l * (rh_hedge + rh_exit) * rh_taker_bps / 1e4
    )
    pnl = d * qty * m_a * (a_exit - maker_px) - d * q_rh * m_l * (rh_exit - rh_hedge) - fees - extra_cost
    return max(0.0, -pnl)


def _side_plan(
    side: str,
    px: float,
    snap: Snapshot,
    other_bids: Mapping[float, float],
    other_asks: Mapping[float, float],
    cfg: Mapping[str, Any],
    opening_allowed: bool,
) -> Tuple[float, float, float]:
    """Return `(close_qty, open_qty, open_wear_usd)` for one side."""
    buy = side == "buy"
    step = snap.meta.qty_step
    signed_pos = snap.position if buy else -snap.position
    close_qty = floor_step(max(0.0, -signed_pos), step)

    if not opening_allowed:
        return close_qty, 0.0, 0.0

    rest_q = snap.resting.bid if buy else snap.resting.ask
    if snap.chain_remaining is not None and side in snap.chain_remaining:
        headroom = max(0.0, cfg["pos_cap_usd"] / px - max(0.0, signed_pos))
        raw_open = floor_step(min(max(0.0, snap.chain_remaining[side]), headroom), step)
    elif snap.batch_view is not None and snap.batch_view.waiting_exit(side):
        raw_open = 0.0
    elif signed_pos > _EPS:
        raw_open = floor_step(rest_q.qty, step) if rest_q is not None else 0.0
    else:
        headroom = max(0.0, cfg["pos_cap_usd"] / px - max(0.0, signed_pos))
        raw_open = floor_step(min(cfg["size_usd"] / px, headroom), step)

    if raw_open <= 0 or raw_open < snap.meta.min_qty or raw_open * px < snap.meta.min_notional:
        return close_qty, 0.0, 0.0

    mults = _multipliers(cfg)
    if mults is None:
        return close_qty, 0.0, 0.0
    m_a, m_l = mults
    if snap.hedge_meta is not None and snap.hedge_book is not None:
        rh_mid = snap.hedge_book.mid()
        q_rh = raw_open * m_a / m_l
        if rh_mid is None or q_rh < snap.hedge_meta.min_qty or q_rh * rh_mid < snap.hedge_meta.min_notional:
            return close_qty, 0.0, 0.0

    max_wear = _finite(cfg.get("max_opening_wear_usd"))
    if max_wear is None or max_wear < 0:
        return close_qty, 0.0, 0.0
    wear = estimate_opening_wear_usd(side, raw_open, px, other_bids, other_asks, snap.hedge_book, cfg)
    if wear is None or wear > max_wear + 1e-12:
        return close_qty, 0.0, 0.0
    return close_qty, raw_open, wear


def _reserve_budgets(
    open_buy: float,
    wear_buy: float,
    open_sell: float,
    wear_sell: float,
    avail: Optional[float],
) -> Tuple[float, float]:
    if avail is None or not math.isfinite(avail) or avail <= 0:
        return 0.0, 0.0
    if open_buy > 0 and open_sell > 0:
        if wear_buy + wear_sell <= avail + 1e-12:
            return open_buy, open_sell
        if min(wear_buy, wear_sell) <= avail + 1e-12:
            return (open_buy, 0.0) if wear_buy <= wear_sell else (0.0, open_sell)
        return 0.0, 0.0
    if open_buy > 0 and wear_buy > avail + 1e-12:
        return 0.0, open_sell
    if open_sell > 0 and wear_sell > avail + 1e-12:
        return open_buy, 0.0
    return open_buy, open_sell


def _make_quote(px: float, close_qty: float, open_qty: float, snap: Snapshot) -> Optional[Quote]:
    total = floor_step(close_qty + open_qty, snap.meta.qty_step)
    if total <= 0 or total < snap.meta.min_qty or total * px < snap.meta.min_notional:
        return None
    return Quote(px, total, reduce_only=False, is_reducing=(open_qty <= 0 and close_qty > 0),
                 open_qty=open_qty)


def decide(snap: Snapshot, cfg: Mapping[str, Any]) -> Desired:
    """Two-sided Arcus best-bid/ask quoting with close/open split, wear & budget gates."""
    if snap.risk_level >= L1 or book_stale(snap.book, snap.now, cfg):
        return Desired()
    bids = _others(snap.book.bids, snap.resting.bid)
    asks = _others(snap.book.asks, snap.resting.ask)
    if not bids or not asks or max(bids) >= min(asks):
        return Desired()
    bid_px = snap.meta.round_px(max(bids), up=False)
    ask_px = snap.meta.round_px(min(asks), up=True)
    if bid_px <= 0 or ask_px <= 0 or bid_px >= ask_px:
        return Desired()

    d_left = _finite(snap.daily_budget_left)
    c_left = _finite(snap.campaign_budget_left)
    avail = min(d_left, c_left) if (d_left is not None and c_left is not None) else None
    params_ok = all((_finite(cfg.get(k)) or 0.0) > 0 for k in SAMPLED_PARAMS)
    first_ts_ok = abs(snap.position) <= _EPS or (
        snap.batch_view is not None and snap.batch_view.first_fill_ts is not None
    )
    opening_allowed = (
        snap.risk_level == L0
        and snap.boost_window_open is True
        and snap.valuation_known is True
        and params_ok
        and first_ts_ok
        and avail is not None
        and avail > 0
    )

    close_b, open_b, wear_b = _side_plan("buy", bid_px, snap, bids, asks, cfg, opening_allowed)
    close_s, open_s, wear_s = _side_plan("sell", ask_px, snap, bids, asks, cfg, opening_allowed)
    open_b, open_s = _reserve_budgets(open_b, wear_b, open_s, wear_s, avail)

    bid_q = _make_quote(bid_px, close_b, open_b, snap)
    ask_q = _make_quote(ask_px, close_s, open_s, snap)
    if bid_q is not None and snap.resting.ask is not None and bid_q.px >= snap.resting.ask.px:
        bid_q = None
    if ask_q is not None and snap.resting.bid is not None and ask_q.px <= snap.resting.bid.px:
        ask_q = None
    return Desired(bid=bid_q, ask=ask_q)
