"""Reward share estimation and Tuesday k calibration (spec 7.3).

The forward model is hand-checked once, then the tests round-trip it: synthetic
weeks generated from a known k must bracket that k, and multi-week intersections
must both find the overlap and say "scoring assumption wrong" on an empty one.
"""
import asyncio
import csv
import datetime as dt
import json
import math
import os
import sys

import pytest
import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from entropy_arb.maker import rewards  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.rewards import (BANDS, BINS, WEEK_MINUTES,  # noqa: E402
                                       Resting, Snapshot, WeekInput, calibrate,
                                       competitor_depth, feasible_intervals, intersect,
                                       load_actuals, load_depth, load_orders, live_quotes,
                                       parse_history, quotes_at_distance, reward_credentials,
                                       reward_curve, reward_week_start, simulate,
                                       simulate_quotes, snapshot_shares)
from entropy_arb.maker.venue_ondo import OndoCredentials, OndoRest  # noqa: E402

import ondo_lp  # noqa: E402  research sampler: the depth CSV schema must stay shared

MID = 1000.0
WEEK0 = reward_week_start(dt.datetime(2026, 11, 10, tzinfo=dt.UTC).timestamp())


def depth_row(**bins):
    out = {f"{s}_{col}": 0.0 for s in ("bid", "ask") for col, _, _ in BINS}
    out |= {k: float(v) for k, v in bins.items()}
    return out


def snaps(n, mid=MID, **bins):
    return [Snapshot(WEEK0 + 60 * i, mid, depth_row(**bins)) for i in range(n)]


def orders(d=3.0, size_usd=5000.0, start=WEEK0, end=math.inf):
    px = {True: MID * (1 - d / 1e4), False: MID * (1 + d / 1e4)}
    return [Resting("b", "buy", px[True], size_usd / px[True], start, end),
            Resting("s", "sell", px[False], size_usd / px[False], start, end)]


def test_depth_columns_and_band_shares_match_the_research_sampler():
    from entropy_arb.maker.gate import BINS as GATE_BINS
    assert [f"{s}_{col}" for s in ("bid", "ask") for col, _, _ in BINS][:7] == ondo_lp.COLS[4:11]
    assert tuple(col for col, _, _ in BINS) == GATE_BINS  # the replay's bin names
    assert [(lo, hi) for lo, hi, _ in BANDS] == [(0.0, 5.0), (5.0, 10.0), (10.0, 25.0)]
    assert [w for _, _, w in BANDS] == [0.85, 0.10, 0.05]


def test_snapshot_share_is_hand_computable_with_k_and_band_weights():
    ours = 5000.0 * math.exp(-0.5 * 3.0)
    # bin 1-2 is scored at the mean of exp(-k d) over the bin, not at its midpoint
    others = 100_000.0 * (math.exp(-0.5 * 1.0) - math.exp(-0.5 * 2.0)) / (0.5 * 1.0)
    share = snapshot_shares([("buy", 3.0, 5000.0)], depth_row(bid_1_2=100_000.0), 0.5)
    assert share[("buy", 0)] == pytest.approx(ours / (ours + others))
    assert share[("sell", 0)] == 0.0  # no quote, no score
    assert share[("buy", 1)] == 0.0  # but the 1-2 bp depth is in band 0, not band 1


def test_wide_bin_is_not_scored_at_its_midpoint():
    # 10-25 bp bin at k=2: a quote at 10 bp must not take the whole band from $100k
    # resting in that bin (the midpoint 17.5 bp would give it ~99%)
    share = snapshot_shares([("buy", 10.0, 100.0)], depth_row(bid_10_25=100_000.0), 2.0)
    others = 100_000.0 * (math.exp(-20.0) - math.exp(-50.0)) / (2.0 * 15.0)
    assert share[("buy", 2)] == pytest.approx(100.0 * math.exp(-20.0) / (100.0 * math.exp(-20.0) + others))
    assert share[("buy", 2)] < 0.05
    assert rewards.bin_weight(5, 0.0) == 1.0


def test_raw_levels_are_scored_at_exact_distance_and_lose_our_own_quote():
    levels = (("buy", 1.4, 20_000.0), ("buy", 3.0, 5_060.0), ("buy", 12.0, 50_000.0), ("sell", 1.4, 9_000.0))
    quotes = [("buy", 3.0, 60.0)]
    comp = rewards.competitor_levels(levels, quotes)
    assert comp[1] == ("buy", 3.0, 5_000.0) and comp[0] == levels[0]
    share = snapshot_shares(quotes, {}, 2.0, comp)
    ours, others = 60.0 * math.exp(-6.0), 20_000.0 * math.exp(-2.8) + 5_000.0 * math.exp(-6.0)
    assert share[("buy", 0)] == pytest.approx(ours / (ours + others))
    assert share[("buy", 2)] == 0.0  # the 12 bp level scores in band 2, where we have nothing


def test_simulate_prefers_levels_over_bins():
    snap_l = Snapshot(WEEK0, MID, depth_row(bid_10_25=1e9), 2.8,
                      levels=(("buy", 1.4, 20_000.0), ("sell", 1.4, 20_000.0)))
    sim = simulate([snap_l], orders(d=3.0, size_usd=60.0), 2.0, 1000.0, minutes=1)
    ours, others = 60.0 * math.exp(-6.0), 20_000.0 * math.exp(-2.8)
    assert sim.share == pytest.approx(0.85 * ours / (ours + others), rel=1e-3)


def test_sub_minute_samples_average_within_their_minute():
    # one minute, two half-weight samples: our quote alone in one, crowded in the other
    alone = Snapshot(WEEK0, MID, {}, 6.0, (("buy", 3.0, 5000.0), ("sell", 3.0, 5000.0)), 0.5)
    crowded = Snapshot(WEEK0 + 30, MID, {}, 2.0, (("buy", 3.0, 5000.0), ("sell", 3.0, 5000.0),
                                                   ("buy", 1.0, 1e9), ("sell", 1.0, 1e9)), 0.5)
    sim = simulate([alone, crowded], orders(d=3.0), 0.0, 1000.0, minutes=1)
    assert sim.share == pytest.approx(0.85 * 0.5, rel=1e-4) and sim.snapshots == 1

def test_raw_depth_loader_samples_the_latest_book_each_minute(tmp_path):
    import gzip as gz

    def frame(ts, bids, asks, market="SNDK-USD.P"):
        t = dt.datetime.fromtimestamp(ts, dt.UTC).isoformat().replace("+00:00", "Z")
        msg = {"type": "update", "channel": "depthBooksPerps",
               "data": [{"market": market, "time": t, "bids": bids, "asks": asks}]}
        return f"{int(ts * 1000)}\t0\t{json.dumps(msg)}\n"

    path = tmp_path / "ondo.raw.tsv.gz"
    with gz.open(path, "wt") as f:  # recorder run 1
        f.write(frame(WEEK0 - 5, [["999.9", "1"]], [["1000.1", "1"]]))
    with gz.open(path, "at") as f:  # a restart appends a second gzip member
        f.write(frame(WEEK0 + 30, [["999.9", "2"]], [["1000.1", "2"]], market="OTHER-USD.P"))
        f.write(frame(WEEK0 + 70, [["999.8", "3"], ["990", "1"]], [["1000.2", "3"]]))
    with gz.open(path, "at") as f:  # today's file: still being written, its tail is torn
        f.write(frame(WEEK0 + 590, [["1", "1"]], [["2000", "1"]]) * 50)
    path.write_bytes(path.read_bytes()[:-20])
    snaps_raw = rewards.load_depth_raw([str(path)], "SNDK-USD.P", WEEK0, WEEK0 + 600,
                                       per_minute=1, max_age=200)
    assert [s.ts - WEEK0 for s in snaps_raw] == [0, 60, 120, 180, 240]  # 300+ is >200 s stale
    sub = rewards.load_depth_raw([str(path)], "SNDK-USD.P", WEEK0, WEEK0 + 120, per_minute=6)
    assert len(sub) == 12 and sum(s.weight for s in sub) == pytest.approx(2.0)
    assert sub[7].ts - WEEK0 == pytest.approx(70) and sub[7].levels[0][2] == pytest.approx(3 * 999.8)
    assert snaps_raw[0].levels == (("buy", pytest.approx(1.0), pytest.approx(999.9)),
                                   ("sell", pytest.approx(1.0), pytest.approx(1000.1)))
    assert snaps_raw[0].spread_bps == pytest.approx(2.0)
    assert len(snaps_raw[2].levels) == 2  # the 100 bp bid is outside every band

def test_score_decays_with_distance_and_k():
    close = simulate(snaps(10, bid_1_2=100_000, ask_1_2=100_000), orders(d=2.0), 1.0, 5625.0)
    far = simulate(snaps(10, bid_1_2=100_000, ask_1_2=100_000), orders(d=4.0), 1.0, 5625.0)
    high_k = simulate(snaps(10, bid_1_2=100_000, ask_1_2=100_000), orders(d=2.0), 3.0, 5625.0)
    assert close.reward_usd > far.reward_usd
    assert close.reward_usd > high_k.reward_usd
    assert 0 < close.share < 1


def test_unquoted_snapshots_count_as_zero_share():
    week = snaps(10, bid_1_2=100_000, ask_1_2=100_000)
    quoted_all = simulate(week, orders(), 1.0, 5625.0)
    quoted_half = simulate(week, [Resting(o.coid, o.side, o.px, o.qty, WEEK0,
                                          WEEK0 + 300) for o in orders()], 1.0, 5625.0)
    assert quoted_half.reward_usd == pytest.approx(quoted_all.reward_usd / 2)
    assert quoted_half.quoted_usd == pytest.approx(quoted_all.quoted_usd / 2)


def test_our_own_quotes_are_removed_from_the_sampled_depth():
    # the sampled row holds nothing but our own $5k at 3.2 bps: we are the whole book
    week = [Snapshot(WEEK0, MID, depth_row(bid_3_4=5000.0))]
    o = [Resting("b", "buy", MID * (1 - 3.2 / 1e4), 5000.0 / (MID * (1 - 3.2 / 1e4)), WEEK0)]
    assert competitor_depth(week[0].depth, live_quotes(o, week[0]))["bid_3_4"] == 0.0
    sim = simulate(week, o, 1.0, 5625.0, minutes=1)
    assert sim.by_band[("buy", 0)] == pytest.approx(1.0)
    assert sim.share == pytest.approx(0.85 / 2)  # one side only: the other side scores 0
    raw = snapshot_shares(live_quotes(o, week[0]), week[0].depth, 1.0)
    # double counting us (at the bin centre, 3.5 bps) would cap the share below one
    assert 0 < raw[("buy", 0)] < sim.by_band[("buy", 0)]



def test_d_target_what_if_removes_the_actual_quotes_not_the_hypothetical_ones():
    week = [Snapshot(WEEK0, MID, depth_row(bid_3_4=5000.0))]
    o = [Resting("b", "buy", MID * (1 - 3.2 / 1e4), 5000.0 / (MID * (1 - 3.2 / 1e4)), WEEK0)]
    sim = simulate_quotes(week, quotes_at_distance(o, 5000.0, 2.0), 1.0, 5625.0, minutes=1,
                          actual_quotes=lambda snap: live_quotes(o, snap))
    assert sim.by_band[("buy", 0)] == pytest.approx(1.0)


def test_minutes_without_a_sample_count_as_zero_share():
    # half the week is covered; the reward is a week-long average, so the rest is zero
    week = snaps(30, bid_1_2=120_000, ask_1_2=120_000)
    dense = simulate(week, orders(), 1.0, 5625.0, minutes=len(week))
    weekly = simulate(week, orders(), 1.0, 5625.0)
    assert weekly.reward_usd == pytest.approx(dense.reward_usd * len(week) / WEEK_MINUTES)
    assert weekly.coverage == pytest.approx(len(week) / WEEK_MINUTES)
    assert dense.coverage == 1.0


def test_synthetic_week_brackets_the_known_k():
    week = snaps(30, bid_1_2=120_000, ask_2_3=180_000)
    o = orders()
    actual = simulate(week, o, 1.2, 5625.0).reward_usd
    curve = {k: s.reward_usd for k, s in reward_curve(week, o, [i / 4 for i in range(21)],
                                                      5625.0).items()}
    intervals, reason = feasible_intervals(actual, curve)
    assert reason == ""
    assert any(lo <= 1.2 <= hi for lo, hi in intervals)


def week_input(actual_k, week=WEEK0, n=30, budget=5625.0, **bins):
    """A week whose actual reward was earned under `actual_k`."""
    snapshot = snaps(n, **bins)
    o = orders()
    return WeekInput(week, simulate(snapshot, o, actual_k, budget).reward_usd, snapshot, o, budget)


def test_multi_week_intersection_narrows_the_estimate():
    ks = [i / 4 for i in range(21)]
    first = week_input(1.0, **{"bid_1_2": 120_000})
    second = week_input(1.5, week=WEEK0 + rewards.WEEK, **{"bid_1_2": 120_000})
    cal = calibrate([first, second], ks=ks, current_k=0.0)
    assert cal.k is not None
    assert cal.weeks[0].intervals == ((0.75, 1.25),)
    assert cal.weeks[1].intervals == ((1.25, 1.75),)
    assert cal.k == ((1.25, 1.25),)
    assert cal.weeks[0].ratio == pytest.approx(cal.weeks[0].actual_usd /
                                               cal.weeks[0].sims[0.0].reward_usd)


def test_empty_intersection_reports_the_scoring_assumption_as_wrong():
    weeks = [week_input(0.25, **{"bid_1_2": 120_000}),
             week_input(4.5, week=WEEK0 + rewards.WEEK, **{"bid_1_2": 120_000})]
    cal = calibrate(weeks, ks=[0.0, 1.0, 2.0, 3.0, 4.0, 5.0], current_k=0.0)
    assert cal.k == ()
    assert "empty" in cal.reason and "scoring assumption" in cal.reason
    assert all(r.intervals for r in cal.weeks)


def test_a_week_with_no_recorded_orders_does_not_blame_k():
    week = snaps(5, bid_1_2=120_000)
    cal = calibrate([WeekInput(WEEK0, 12.5, week, [], 5625.0)], ks=[0.0, 1.0], current_k=0.0)
    assert cal.k == ()
    assert "no resting orders" in cal.reason


def test_actual_outside_the_grid_names_the_direction_to_extend():
    week = snaps(5, bid_1_2=120_000)
    o = orders()
    curve = {k: s.reward_usd for k, s in reward_curve(week, o, [1.0, 2.0], 5625.0).items()}
    high = feasible_intervals(1e9, curve)
    low = feasible_intervals(0.0, curve)
    assert high[0] == () and "outside the simulated range" in high[1]
    assert low[0] == () and "outside the simulated range" in low[1]


def test_feasible_intervals_keep_disjoint_pieces_and_intersection_respects_them():
    # a W-shaped curve brackets two separate ranges
    curve = {0.0: 1.0, 1.0: 5.0, 2.0: 5.0, 3.0: 1.0, 4.0: 5.0}
    intervals, reason = feasible_intervals(2.0, curve)
    assert reason == "" and intervals == ((0.0, 1.0), (2.0, 4.0))
    assert intersect(intervals, ((0.5, 3.5),)) == ((0.5, 1.0), (2.0, 3.5))
    # hulls overlap (both span 0-4) but the pieces never meet: an empty intersection
    assert intersect(((0.0, 1.0), (3.0, 4.0)), ((1.5, 2.5),)) == ()


def test_d_target_suggestion_stays_inside_the_reward_slack():
    # competitors sit at the touch, so widening our quote costs real share
    week = snaps(20, bid_0_1=20_000, ask_0_1=20_000)
    w = WeekInput(WEEK0, simulate(week, orders(), 0.5, 5625.0).reward_usd, week, orders(), 5625.0)
    tight = calibrate([w], ks=[0.0, 0.5, 1.0], current_k=0.0, d_candidates=[2.0, 3.0, 4.5],
                      d_slack=0.10, size_usd=5000.0)
    assert tight.d_curve[2.0] >= tight.d_curve[3.0] >= tight.d_curve[4.5]
    assert tight.suggested_d_target_bps == 2.0
    loose = calibrate([w], ks=[0.0, 0.5, 1.0], current_k=0.0, d_candidates=[2.0, 3.0, 4.5],
                      d_slack=1.0, size_usd=5000.0)
    assert loose.suggested_d_target_bps == 4.5


def test_quotes_at_distance_replaces_live_quotes_only():
    o = orders(start=WEEK0, end=WEEK0 + 120)
    q = quotes_at_distance(o, 2000.0, 4.0)
    assert q(Snapshot(WEEK0, MID, depth_row())) == [("buy", 4.0, 2000.0), ("sell", 4.0, 2000.0)]
    assert q(Snapshot(WEEK0 + 120, MID, depth_row())) == []


# ---------------------------------------------------------------- ledger input

def test_orders_rest_from_intent_to_final_and_shrink_with_fills():
    led = Ledger(":memory:")
    led.append("intent", ts=WEEK0, market="SNDK-USD.P", venue="ondo", coid="b1",
               action="place", side="buy", px=999.7, qty=5.0, reduce_only=False)
    led.append("intent", ts=WEEK0, market="SNDK-USD.P", venue="lighter", coid="h1",
               action="place", side="sell", px=1000.0, qty=5.0, ioc=True)
    led.append("fill", ts=WEEK0 + 30, market="SNDK-USD.P", venue="ondo", coid="b1",
               fill_id="f1", side="buy", px=999.7, qty=2.0, fee=0.0)
    led.append("order_final", ts=WEEK0 + 60, market="SNDK-USD.P", venue="ondo", coid="b1",
               state="canceled", filled=2.0)
    (o,) = load_orders(led, "SNDK-USD.P")
    assert (o.side, o.px, o.qty) == ("buy", 999.7, 5.0)
    assert o.live_at(WEEK0) and o.live_at(WEEK0 + 59)
    assert not o.live_at(WEEK0 + 60)
    assert o.remaining(WEEK0 + 29) == 5.0 and o.remaining(WEEK0 + 30) == 3.0
    assert live_quotes([o], Snapshot(WEEK0 + 30, MID, depth_row()))[0][1] == pytest.approx(3.0)


def _place(led: Ledger, ts: float, coid: str) -> None:
    """Append a resting Ondo SNDK buy-quote place intent for tests."""
    led.append("intent", ts=ts, market="SNDK-USD.P", venue="ondo", coid=coid,
               action="place", side="buy", px=999.7, qty=5.0, reduce_only=False)


def test_load_orders_truncates_orphans_at_matching_cancel_all_only():
    led = Ledger(":memory:")
    _place(led, WEEK0, "b1")
    # Other markets and other hedge venues must not close our resting Ondo SNDK order.
    led.append("cancel_all", ts=WEEK0 + 10, market="OTHER", venue="ondo")
    led.append("cancel_all", ts=WEEK0 + 12, market="SNDK-USD.P", venue="lighter")
    led.append("cancel_all", ts=WEEK0 + 20, market="SNDK-USD.P", venue="ondo")
    # Same timestamp as the cancel_all, but higher seq: must remain open.
    _place(led, WEEK0 + 20, "b2")
    o1, o2 = load_orders(led, "SNDK-USD.P")
    assert (o1.coid, o1.end) == ("b1", WEEK0 + 20)
    assert (o2.coid, o2.end) == ("b2", math.inf)


def test_load_orders_truncates_orphans_at_run_restart_and_keeps_latest_open():
    led = Ledger(":memory:")
    _place(led, WEEK0, "b1")
    led.append("run", ts=WEEK0 + 25, instance="sndk-live", config_hash="h", commit="c")
    _place(led, WEEK0 + 30, "b2")
    o1, o2 = load_orders(led, "SNDK-USD.P")
    assert (o1.coid, o1.end) == ("b1", WEEK0 + 25)
    assert (o2.coid, o2.end) == ("b2", math.inf)


def test_load_orders_keeps_finalized_order_end_and_clamps_orphan_clock_skew():
    led = Ledger(":memory:")
    _place(led, WEEK0 + 100, "b1")
    led.append("order_final", ts=WEEK0 + 105, market="SNDK-USD.P", venue="ondo", coid="b1",
               state="canceled", filled=0.0)
    # Later cancel_all with an earlier timestamp must not shorten an already-finalized order.
    led.append("cancel_all", ts=WEEK0 + 103, market="SNDK-USD.P", venue="ondo")
    _place(led, WEEK0 + 200, "b2")
    # Earlier step timestamp on a later seq cancel_all must clamp to start.
    led.append("cancel_all", ts=WEEK0 + 199.5, market="SNDK-USD.P", venue="ondo")
    o1, o2 = load_orders(led, "SNDK-USD.P")
    assert (o1.coid, o1.end) == ("b1", WEEK0 + 105)
    assert (o2.coid, o2.end) == ("b2", WEEK0 + 200)


def test_load_orders_drops_orders_that_never_rested():
    led = Ledger(":memory:")
    for coid, state in (("lost", "lost"), ("rej", "rejected"), ("ok", "canceled")):
        _place(led, WEEK0, coid)
        led.append("order_final", ts=WEEK0 + 30, market="SNDK-USD.P", venue="ondo", coid=coid,
                   state=state, filled=0.0)
    assert [o.coid for o in load_orders(led, "SNDK-USD.P")] == ["ok"]


def test_depth_loader_filters_market_and_week(tmp_path):
    path = tmp_path / "depth.csv"
    cols = ["time_utc", "market", "mid", "spread_bps"] + [
        f"{s}_{c}" for s in ("bid", "ask") for c, _, _ in BINS]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        w.writerow(["2026-11-09T00:00:00+00:00", "SNDK", "1000", "2"] + [1.0] * 14)
        w.writerow(["2026-11-09T00:01:00+00:00", "OTHER", "1000", "2"] + [1.0] * 14)
        w.writerow(["2026-11-16T00:00:00+00:00", "SNDK", "1000", "2"] + [1.0] * 14)
    rows = load_depth(str(path), "SNDK", WEEK0, WEEK0 + rewards.WEEK)
    assert len(rows) == 1 and rows[0].depth["bid_0_1"] == 1.0


# ------------------------------------------------------- reward history input

def test_parse_history_accepts_the_plausible_response_shapes():
    week = dt.datetime(2026, 11, 3, tzinfo=dt.UTC).timestamp()
    assert reward_week_start(week) == week  # 2026-11-03 is a Tuesday: a week starts there
    for payload in ({"result": [{"weekStartUnix": 1793664000, "makerUSDC": "12.5"}]},
                    {"result": {"weeks": [{"weekStart": "2026-11-03", "amount": 12.5}]}},
                    [{"week_start": 1793664000, "usdc": 12.5}]):
        assert parse_history(payload) == {week: 12.5}


def test_parse_history_handles_the_recorded_live_container():
    fixture = os.path.join(os.path.dirname(__file__), "fixtures",
                           "ondo-rewards-history-empty.json")
    payload = json.loads(open(fixture).read())
    assert payload["result"]["weeks"] == []
    assert parse_history(payload) == {}


def test_parse_history_skips_rows_without_a_week_or_an_amount():
    assert parse_history({"result": [{"makerUSDC": 3.0}, {"weekStartUnix": 1.0}]}) == {}


def test_reward_credentials_default_to_production_but_honour_an_explicit_base():
    prod = reward_credentials({"ONDO_API_KEY_ID": "k", "ONDO_API_SECRET": "s"})
    assert prod.base_url == "https://api.ondoperps.xyz"
    sandbox = reward_credentials({"ONDO_API_KEY_ID": "k", "ONDO_API_SECRET": "s",
                                  "ONDO_SANDBOX_BASE_URL": "https://sandbox.example"})
    assert sandbox.base_url == "https://sandbox.example"


def test_reward_credentials_prefer_production_keys_when_sandbox_keys_also_exist():
    prod = reward_credentials({"ONDO_SANDBOX_API_KEY_ID": "sb-k",
                               "ONDO_SANDBOX_API_SECRET": "sb-s",
                               "ONDO_API_KEY_ID": "prod-k",
                               "ONDO_API_SECRET": "prod-s"})
    assert (prod.key_id, prod.secret, prod.base_url, prod.ws_url) == (
        "prod-k", "prod-s", "https://api.ondoperps.xyz", "wss://api.ondoperps.xyz/ws")


def test_reward_history_calls_the_authenticated_endpoint():
    calls = []

    async def transport(method, path, headers, body):
        calls.append((method, path, dict(headers)))
        return 200, {"success": True, "result": [{"weekStartUnix": 1793664000,
                                                  "makerUSDC": 1.0}]}

    rest = OndoRest(OndoCredentials("key", "s3cret"), transport=transport, clock_ms=lambda: 123)
    payload = asyncio.run(rest.reward_history())
    assert calls[0][0:2] == ("GET", "/v1/rewards/v2/history")
    assert calls[0][2]["ONDO-KEY-ID"] == "key" and "ONDO-SIGN" in calls[0][2]
    assert next(iter(parse_history(payload).values())) == 1.0


def test_load_actuals_reads_csv_and_json(tmp_path):
    csv_path = tmp_path / "a.csv"
    csv_path.write_text("week,usd\n2026-11-10,12.5\n2026-11-17,7\n")
    got = load_actuals(str(csv_path))
    assert got[WEEK0] == 12.5 and got[WEEK0 + rewards.WEEK] == 7.0
    json_path = tmp_path / "a.json"
    json_path.write_text(json.dumps({"2026-11-10": 3.25}))
    assert load_actuals(str(json_path)) == {WEEK0: 3.25}


# ------------------------------------------------------------------- one command

def test_cli_prints_the_interval_the_ratio_and_the_d_target(tmp_path, capsys):
    root = os.path.join(os.path.dirname(__file__), "..")
    depth_path, ledger_path = tmp_path / "depth.csv", tmp_path / "ledger.db"
    cols = ["time_utc", "market", "mid", "spread_bps"] + [
        f"{s}_{c}" for s in ("bid", "ask") for c, _, _ in BINS]
    with open(depth_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for i in range(60):
            ts = dt.datetime.fromtimestamp(WEEK0 + 60 * i, dt.UTC).isoformat()
            row = [0.0] * 14
            row[1] = 120_000.0  # bid_1_2
            row[8] = 120_000.0  # ask_1_2
            w.writerow([ts, "SNDK", "1000", "2"] + row)
    led = Ledger(str(ledger_path))
    for o in orders():
        led.append("intent", ts=WEEK0, market="SNDK-USD.P", venue="ondo", coid=o.coid,
                   action="place", side=o.side, px=o.px, qty=o.qty, reduce_only=False)
    led.close()

    week = snaps(60, bid_1_2=120_000, ask_1_2=120_000)
    actual = simulate(week, orders(), 1.0, 5625.0).reward_usd
    code = rewards.main(["--config", os.path.join(root, "maker.example.yaml"),
                         "--depth-csv", str(depth_path), "--ledger", str(ledger_path),
                         "--week", "2026-11-10", "--actual", repr(actual),
                         "--market-budget", "5625"])
    out = capsys.readouterr().out
    assert code == 0
    assert "k interval [0.75, 1.25]" in out
    assert "ratio" in out and "suggested d_target" in out
