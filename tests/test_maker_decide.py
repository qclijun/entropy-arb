"""decide: spec section 5 quoting rules as a pure function of the snapshot."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dataclasses import replace

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.maker.strategy import Desired, Quote, Snapshot, decide, decide_unwind  # noqa: E402
from entropy_arb.maker.venue import MarketMeta  # noqa: E402

META = MarketMeta(qty_step=0.001, min_notional=10.0, price_tick=0.01)
CFG = {"size_usd": 2000.0, "pos_cap_usd": 6000.0, "d_target_bps": 3.0, "d_cap_bps": 4.5,
       "d_min_bps": 2.0, "d_max_bps": 4.0, "ahead_depth_min_usd": 1000.0, "t_stale_book_sec": 5.0}
# others: $10k at the touch 999.90 / 1000.10 -> mid 1000.00
BIDS = {999.9: 10.0, 999.8: 1.0}
ASKS = {1000.1: 10.0, 1000.2: 1.0}


def snap(bids=None, asks=None, position=0.0, resting=Desired(), age=0.0, meta=META):
    b = OrderBook()
    b.bids, b.asks = dict(BIDS if bids is None else bids), dict(ASKS if asks is None else asks)
    for q, levels in ((resting.bid, b.bids), (resting.ask, b.asks)):  # venue book includes our orders
        if q:
            levels[q.px] = levels.get(q.px, 0.0) + q.qty
    b.ready, b.alive_ts = True, 100.0
    return Snapshot(book=b, meta=meta, now=100.0 + age, position=position, resting=resting)


def test_both_sides_rest_d_target_from_mid_rounded_away_and_sized_down():
    d = decide(snap(), CFG)
    # 3 bps: 999.70 / 1000.30; $2000 -> 2.0006 -> 2.000 and 1.9994 -> 1.999
    assert d == Desired(bid=Quote(999.7, 2.0), ask=Quote(1000.3, 1.999))


def test_one_tick_behind_the_touch_wins_when_it_is_farther_than_d_target():
    d = decide(snap(bids={999.6: 10.0}, asks={1000.4: 10.0}), CFG)
    assert (d.bid.px, d.ask.px) == (999.59, 1000.41)  # 4.1 bps, inside d_cap 4.5


def test_side_beyond_d_cap_is_not_quoted_no_fallback_to_wider_band():
    d = decide(snap(bids={999.5: 10.0}, asks={1000.5: 10.0}), CFG)  # touch+1 tick = 5.1 bps
    assert d == Desired()


def test_too_little_depth_ahead_skips_the_side():
    d = decide(snap(bids={999.9: 0.5, 999.65: 10.0}), CFG)  # only $500 better than 999.70
    assert d.bid is None and d.ask is not None


def test_venue_impact_quote_size_raises_or_supplies_ahead_depth_floor():
    # venue reports higher impact depth ($2k) than config ($1k): $1.5k ahead skips, $2.1k quotes
    higher = replace(META, impact_quote_size=2000.0)
    assert decide(snap(bids={999.9: 1.5, 999.65: 10.0}, meta=higher), CFG).bid is None
    assert decide(snap(bids={999.9: 2.1, 999.65: 10.0}, meta=higher), CFG).bid is not None

    # config set to 0 tracks venue impact_quote_size ($500) directly
    cfg_zero = {**CFG, "ahead_depth_min_usd": 0.0}
    venue_only = replace(META, impact_quote_size=500.0)
    assert decide(snap(bids={999.9: 0.4, 999.65: 10.0}, meta=venue_only), cfg_zero).bid is None
    assert decide(snap(bids={999.9: 0.6, 999.65: 10.0}, meta=venue_only), cfg_zero).bid is not None

    # config floor ($1k) is never lowered by a smaller venue value ($500)
    assert decide(snap(bids={999.9: 0.7, 999.65: 10.0}, meta=venue_only), CFG).bid is None


def test_our_orders_are_removed_before_mid_and_ahead_depth():
    # our 2.0 bid at 999.72 shares nothing with others; our ask sits inside the spread
    resting = Desired(bid=Quote(999.72, 2.0), ask=Quote(1000.05, 1.0))
    d = decide(snap(resting=resting), CFG)
    assert d.bid == Quote(999.72, 2.0)    # mid still 1000.00 -> 2.8 bps, kept
    assert d.ask is None                  # our ask is the best ask: cancel at once


def test_stale_or_crossed_book_quotes_nothing():
    live = Desired(bid=Quote(999.72, 2.0), ask=Quote(1000.28, 2.0))
    assert decide(snap(age=5.1, resting=live), CFG) == Desired()
    assert decide(snap(bids={1000.2: 10.0}, resting=live), CFG) == Desired()


def test_one_sided_book_freezes_the_other_side_and_places_nothing_new():
    assert decide(snap(asks={}), CFG) == Desired()
    d = decide(snap(asks={}, resting=Desired(bid=Quote(999.72, 2.0), ask=Quote(1000.28, 2.0))), CFG)
    assert d == Desired(bid=Quote(999.72, 2.0))   # our ask alone is the touch: dropped


def test_below_min_notional_is_not_quoted():
    assert decide(snap(), {**CFG, "size_usd": 9.0}) == Desired()


def test_position_cap_shrinks_then_stops_the_adding_side_only():
    near = decide(snap(position=4.5), CFG)          # $4.5k long, cap $6k -> $1.5k headroom
    # headroom at the order's own price: $6000 / 999.70 - 4.5 = 1.5018 -> 1.501
    assert near.bid == Quote(999.7, 1.501) and near.ask == Quote(1000.3, 1.999)
    full = decide(snap(position=6.0), CFG)
    assert full.bid is None and full.ask == Quote(1000.3, 1.999)   # reducing side: not enlarged
    short = decide(snap(position=-6.0), CFG)
    assert short.ask is None and short.bid == Quote(999.7, 2.0)


def test_live_order_inside_band_is_kept_outside_band_is_repriced():
    keep = decide(snap(resting=Desired(bid=Quote(999.65, 1.2))), CFG)   # 3.5 bps
    assert keep.bid == Quote(999.65, 2.0)   # same price; desired qty, never topped up by core
    move = decide(snap(resting=Desired(bid=Quote(999.85, 2.0))), CFG)   # 1.5 bps < d_min
    assert move.bid == Quote(999.7, 2.0)


def test_live_order_that_lost_its_position_is_cancelled():
    thin = decide(snap(bids={999.9: 0.5, 999.6: 10.0}, resting=Desired(bid=Quote(999.65, 2.0))), CFG)
    assert thin.bid is None                # only $500 ahead
    wide = decide(snap(resting=Desired(bid=Quote(999.54, 2.0))), CFG)   # 4.6 bps > d_cap
    assert wide.bid is None


def test_out_of_band_order_stays_when_no_valid_new_price_exists():
    # 4.5 bps is beyond d_max but still valid; the 3 bp target has only $500 ahead
    d = decide(snap(bids={999.9: 0.5, 999.6: 10.0}, resting=Desired(bid=Quote(999.55, 2.0))), CFG)
    assert d.bid == Quote(999.55, 2.0)


def test_monday_unwind_quotes_the_whole_position_at_the_reducing_best_only():
    long = decide_unwind(snap(position=1.2345), CFG)
    assert long == Desired(ask=Quote(1000.1, 1.234, reduce_only=True))   # joins others' best ask
    short = decide_unwind(snap(position=-0.5), CFG)
    assert short == Desired(bid=Quote(999.9, 0.5, reduce_only=True))
    assert decide_unwind(snap(position=0.005), CFG) == Desired()          # below min notional


def test_monday_unwind_ignores_its_own_order_and_holds_on_a_one_sided_or_stale_book():
    ours = Quote(1000.1, 1.0, reduce_only=True)
    d = decide_unwind(snap(position=1.0, resting=Desired(ask=ours)), CFG)
    assert d == Desired(ask=ours)                                          # still at others' best
    plain = Quote(1000.1, 1.0)                    # resting() does not carry the flag
    assert decide_unwind(snap(position=1.0, asks={}, resting=Desired(ask=plain)), CFG) == Desired(ask=ours)
    assert decide_unwind(snap(position=1.0, age=6.0), CFG) == Desired()   # stale: cancel


# --- Lighter guard (fair = hedge-venue mid on Ondo's level) and anti-flicker hold ---
GUARD = {**CFG, "guard_cancel_bps": 1.0, "guard_place_bps": 2.0, "t_min_rest_sec": 5.0}


def gsnap(fair, **kw):
    return replace(snap(**kw), fair=fair)


def test_guard_without_a_fair_price_quotes_nothing():
    assert decide(gsnap(None), GUARD) == Desired()


def test_guard_skips_the_side_the_hedge_venue_is_moving_toward():
    assert decide(gsnap(1000.0), GUARD) == decide(snap(), CFG)  # 3 bps clear of fair: both sides
    d = decide(gsnap(1000.15), GUARD)  # Lighter up: our 1000.30 ask is only 1.5 bps above fair
    assert d.ask is None and d.bid == Quote(999.7, 2.0)


def test_guard_hysteresis_keeps_a_live_order_until_the_cancel_line():
    live = Desired(ask=Quote(1000.3, 1.999, placed_at=100.0))
    kept = decide(gsnap(1000.15, resting=live, age=1.0), GUARD)  # 1.5 bps: below place, above cancel
    assert kept.ask == Quote(1000.3, 1.999)
    dropped = decide(gsnap(1000.22, resting=live, age=0.1), GUARD)  # 0.8 bps: picked off next
    assert dropped.ask is None


def test_an_order_that_drifted_beyond_d_cap_rests_the_minimum_before_cancelling():
    live = Desired(ask=Quote(1000.5, 1.999, placed_at=100.0))  # 5 bps from mid 1000.00 > d_cap
    cfg = {**GUARD, "t_stale_book_sec": 60.0}  # keep the book fresh past t_min_rest
    assert decide(gsnap(1000.0, resting=live, age=1.0), cfg).ask == Quote(1000.5, 1.999)
    later = decide(gsnap(1000.0, resting=live, age=6.0), cfg)
    assert later.ask is None and later.bid is not None  # only the drifted order goes


def test_an_order_that_became_the_touch_is_cancelled_at_once():
    live = Desired(ask=Quote(1000.3, 1.999, placed_at=100.0))
    d = decide(gsnap(1000.0, asks={1000.4: 10.0}, resting=live, age=0.5), GUARD)  # ours is best
    assert d.ask is None


def test_an_empty_side_says_why_so_the_cancel_can_be_logged():
    live = Desired(ask=Quote(1000.3, 1.999, placed_at=100.0))
    assert decide(gsnap(None), GUARD).why == {"buy": "no_fair", "sell": "no_fair"}
    assert decide(gsnap(1000.22, resting=live, age=0.1), GUARD).why["sell"] == "guard"
    assert decide(gsnap(1000.0, asks={1000.4: 10.0}, resting=live, age=0.5), GUARD).why["sell"] == "touch"
    drifted = Desired(ask=Quote(1000.5, 1.999, placed_at=100.0))
    cfg = {**GUARD, "t_stale_book_sec": 60.0}
    assert decide(gsnap(1000.0, resting=drifted, age=6.0), cfg).why["sell"] == "rested_out"
    assert decide(snap(age=6.0), CFG).why == {"buy": "stale_book", "sell": "stale_book"}


# --- Fair-value-centered quoting within Ondo reward constraints ---
FAIR_CFG = {**GUARD, "fair_center": True}


def test_fair_center_shifts_quotes_with_fair_while_respecting_reward_and_guard_bounds():
    # Ondo mid = 1000.00 (bids 999.90 / asks 1000.10, depth $10k each at touch),
    # fair = 1000.12 (+1.2 bps above Ondo mid):
    # - old Ondo-centered quoting skips ask (1000.30 is only 1.8 bps > fair < guard_place 2.0)
    # - fair_center shifts ask outward to 1000.42 (3.0 bps above fair, 4.2 bps <= d_cap 4.5!)
    # - fair_center shifts bid inward to 999.82 (3.0 bps below fair), behind touch & $10k ahead
    d = decide(gsnap(1000.12), FAIR_CFG)
    assert d.bid == Quote(999.81, 2.0)  # floor(1000.12 * 0.9997) = 999.81
    assert d.ask == Quote(1000.43, 1.999)  # ceil(1000.12 * 1.0003) = 1000.43

    # Safe side clamped by ahead_depth wall when fair moves far away:
    # fair = 1000.24 (+2.4 bps): ideal bid 999.94 is inside touch 999.90 (0 ahead < $1000),
    # so bid clamps to behind touch + $1000 ahead (999.89). Ask ideal 1000.54 > d_cap 4.5 (1000.45),
    # so ask clamps at 1000.45 (which is 2.10 bps >= guard_place 2.0 above fair 1000.24!).
    d2 = decide(gsnap(1000.24), FAIR_CFG)
    assert d2.bid == Quote(999.89, 2.0)
    assert d2.ask == Quote(1000.45, 1.999)

    # Multi-level ahead-depth wall: touch 999.90 has only $500 (<$1000), 999.80 brings cumulative
    # depth >$1000 -> bid clamps behind 999.80 at 999.79 (not 999.89 behind touch).
    d3 = decide(gsnap(1000.24, bids={999.9: 0.5, 999.8: 10.0}), FAIR_CFG)
    assert d3.bid == Quote(999.79, 2.0)

    # Guard bound pushes target outward into [guard_place, d_cap] when d_target < guard_place:
    tight_target = {**FAIR_CFG, "d_target_bps": 1.0}
    d4 = decide(gsnap(1000.24), tight_target)
    assert d4.ask == Quote(1000.45, 1.999)  # ceil(1000.24 * 1.0002) = 1000.45 (clamped from 1000.35)


def test_fair_center_returns_no_valid_price_when_feasible_interval_is_empty_and_checks_deadband():
    # fair = 1000.30 (+3.0 bps): ask needs >= 1000.50 (guard_place 2.0) > d_cap 1000.45 -> empty!
    d = decide(gsnap(1000.30), FAIR_CFG)
    assert d.ask is None and d.why["sell"] == "no_valid_price"
    assert d.bid == Quote(999.89, 2.0)

    # Deadband hysteresis relative to fair: live ask at 1000.42 is 3.6 bps above fair=1000.06
    # (inside [d_min=2.0, d_max=4.0] & <= d_cap=4.5 from Ondo mid) -> kept!
    # if fair drops to 999.90, 1000.42 is 5.2 bps above fair (> d_max 4.0) -> reprices toward fair!
    live = Desired(ask=Quote(1000.42, 1.999, placed_at=100.0))
    kept = decide(gsnap(1000.06, resting=live, age=1.0), FAIR_CFG)
    assert kept.ask == Quote(1000.42, 1.999)
    repriced = decide(gsnap(999.90, resting=live, age=1.0), FAIR_CFG)
    assert repriced.ask == Quote(1000.20, 1.999)

    # fair_center without guard_cancel_bps still requires fair
    no_guard_fair = {**CFG, "fair_center": True}
    assert decide(gsnap(None), no_guard_fair).why == {"buy": "no_fair", "sell": "no_fair"}


def test_inventory_skew_moves_the_reducing_side_closer_and_the_adding_side_farther():
    cfg = {**CFG, "skew_bps": 1.0}
    d = decide(snap(position=-3.0), cfg)  # short $3000 of a $6000 cap: r = -0.5, shift 0.5 bps
    assert (d.bid.px, d.ask.px) == (999.75, 1000.35)  # buy 2.5 bps, sell 3.5 bps
    assert decide(snap(position=3.0), cfg).bid.px == 999.65  # long: mirror image
    assert decide(snap(position=-3.0), CFG).bid.px == 999.7  # skew off: unchanged


def test_inventory_skew_shifts_the_keep_band_and_clamps_to_d_min_d_max():
    cfg = {**CFG, "skew_bps": 1.0}
    rest = Desired(bid=Quote(999.6, 2.0), ask=Quote(1000.3, 1.999))  # buy 4 bps, sell 3 bps
    d = decide(snap(position=-3.0, resting=rest), cfg)
    assert d.bid.px == 999.75   # buy band now [2, 3.5]: 4 bps is out, repriced
    assert d.ask.px == 1000.3   # sell band now [2.5, 4]: 3 bps stays
    far = decide(snap(position=-3.0), {**cfg, "skew_bps": 5.0})  # shift 2.5: clamps to d_min / d_max
    assert (far.bid.px, far.ask.px) == (999.8, 1000.4)
