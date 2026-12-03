from calendar import timegm

import pytest

from entropy_arb.cross import gate, sim


def utc(*ymdhms: int) -> int:
    return timegm((*ymdhms, 0, 0, 0))


def test_regular_trading_hours_are_4_to_20_new_york_on_weekdays():
    assert gate.in_rth(utc(2026, 12, 1, 9, 0, 0))          # Tue 04:00 EST
    assert not gate.in_rth(utc(2026, 12, 1, 8, 59, 59))
    assert gate.in_rth(utc(2026, 12, 2, 0, 59, 59))        # Tue 19:59:59 EST
    assert not gate.in_rth(utc(2026, 12, 2, 1, 0, 0))
    assert not gate.in_rth(utc(2026, 12, 5, 15, 0, 0))     # Saturday
    assert gate.in_rth(utc(2026, 7, 1, 8, 0, 0))           # 04:00 EDT
    assert not gate.in_rth(utc(2026, 7, 1, 7, 59, 59))


def test_a_round_collects_funding_on_each_hour_it_holds_both_legs():
    h = utc(2026, 12, 1, 11, 0, 0)
    r = sim.Round(t_in=h - 1800, t_out=h + 3600, side=-1, pnl_bps=0.0, reason="revert")   # short A, long B
    rates_a = {h - 3600: 9.0, h: 1e-4, h + 3600: 9.0}      # positive: longs pay shorts
    rates_b = {h - 3600: 0.0, h: 2e-4, h + 3600: 0.0}      # the 10:00 and 12:00 rates must not count
    # held at 11:00 only (closed at 12:00 sharp): A short receives $0.05, B long pays $0.10
    assert gate.round_funding(r, 500.0, rates_a, rates_b) == pytest.approx(-0.05)
    flipped = sim.Round(r.t_in, r.t_out, 1, 0.0, "revert")
    assert gate.round_funding(flipped, 500.0, rates_a, rates_b) == pytest.approx(0.05)


def test_the_first_leg_fills_when_the_book_a_second_later_is_within_the_cap():
    base = (99.0, 101.0, 98.9, 101.1)                       # bid, ask, sell fill, buy fill
    q = {100: base, 101: (99.0, 101.0, 98.9 * (1 - 3.1e-4), 101.1 * (1 + 2.9e-4)),
         200: base, 201: (99.0, 101.0, 98.9 * (1 - 2.9e-4), 101.1 * (1 + 3.1e-4)),
         300: base, 400: base}                              # nothing at 301
    rounds = [sim.Round(100, 300, -1, 0.0, "revert"),       # opens short A / long B, closes the reverse
              sim.Round(200, 400, 1, 0.0, "open")]          # still held when data ended: no close sent
    # first leg is B: buys at 100 (ok), sells at 200 (ok), sells at 300 (no book a second later)
    assert gate.first_leg_fills(rounds, q, is_a=False, cap_bps=3.0) == {
        "open": {"orders": 2, "missed": 0, "unknown": 0},
        "close": {"orders": 1, "missed": 0, "unknown": 1}}
    # first leg is A: sells at 100 (3.1bp worse), buys at 200 (3.1bp worse)
    assert gate.first_leg_fills(rounds, q, is_a=True, cap_bps=3.0)["open"] == {"orders": 2, "missed": 2, "unknown": 0}


def test_paper_rounds_pair_with_the_nearest_same_side_replay_round_once():
    paper = [{"t_in": t, "side": s} for t, s in
             [(100, -1), (500, 1), (900, -1), (2000, 1), (3000, 1), (3001, 1)]]
    replay = [sim.Round(t, t + 60, s, 0.0, "revert") for t, s in
              [(102, -1), (500, -1), (906, -1), (1997, 1), (2001, 1), (3000, 1)]]
    # 500: other side; 900: 6s away; 2000: 2001 is nearer than 1997; 3000 taken once
    assert gate.match_rounds(paper, replay, tol=5) == [(0, 0), (3, 4), (4, 5)]


def test_gate_one_needs_fifty_rounds_net_positive():
    assert gate.gate1(rounds=50, net_usd=0.01)
    assert not gate.gate1(rounds=49, net_usd=10.0)
    assert not gate.gate1(rounds=60, net_usd=0.0)


def test_gate_two_needs_three_paper_days_net_positive_within_half_of_the_replay():
    assert gate.gate2(days=3.0, paper_usd_day=6.0, replay_usd_day=4.0)
    assert not gate.gate2(days=3.0, paper_usd_day=6.1, replay_usd_day=4.0)
    assert gate.gate2(days=3.0, paper_usd_day=2.0, replay_usd_day=4.0)
    assert not gate.gate2(days=2.9, paper_usd_day=4.0, replay_usd_day=4.0)
    assert not gate.gate2(days=3.0, paper_usd_day=-1.0, replay_usd_day=-1.0)
    assert not gate.gate2(days=3.0, paper_usd_day=1.0, replay_usd_day=-1.0)


def test_xgate_picks_the_pair_on_the_named_venues_when_the_collector_records_more(tmp_path):
    import os
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
    import xgate
    from entropy_arb.cross import store
    from entropy_arb.cross.symbols import Market
    ms = [Market(v, "ANT", n) for v, n in (("arcus", "ANT-PERP"), ("lighter", "170"), ("hl-xyz", "xyz:ANT"),
                                           ("lighter-rh", "9"))]
    store.write_manifest(tmp_path, "2026-12-02", ms, {"interval": 1, "depth_usd": 25000})
    a, b, _ = xgate.pair_of(tmp_path, "ANT", ["lighter", "arcus"])
    assert {a.id, b.id} == {"arcus.ANT", "lighter.ANT"}
    with pytest.raises(SystemExit):
        xgate.pair_of(tmp_path, "ANT", ["arcus", "hl"])
