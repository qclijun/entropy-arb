import math

from entropy_arb.cross import live, sim

P = sim.Params(notional=500.0, interval=1, window=60, min_fill=0.5, stop_bps=30.0, max_hold=40)


def quotes():
    """A oscillates +-40bp around B with gaps: a dropped A tick, a 5s hole, a stale stretch."""
    qa, qb = {}, {}
    for t in range(1000, 1600):
        if t % 37 in (0, 1) or 1300 <= t < 1305:      # 3s gaps: just within the replay's max gap
            continue
        dev = 40 * math.sin(t / 9) + (60 if 1450 <= t < 1500 else 0)   # a level shift trips a stop
        a = 100 * math.exp(dev / 1e4)
        qa[t] = (a - 0.01, a + 0.01, a - 0.012, a + 0.012)
        qb[t] = (99.99, 100.01, 99.988, 100.012)
    return qa, qb


def test_live_pair_trades_exactly_like_the_replay():
    qa, qb = quotes()
    start = 1100                                        # earlier ticks only warm the center
    s = sim.spreads(qa, qb, P, start_ts=start)
    want = [r for r in sim.simulate(qa, qb, s, 5.0, 2.0, P) if r.reason != "open"]
    pair = live.Pair(5.0, 2.0, P)
    got = []
    for t in range(1000, 1600):
        a, b = qa.get(t), qb.get(t)
        if t < start:
            pair.warm(t, a, b)
            continue
        ev = pair.step(t, a, b)
        if ev and ev["kind"] == "round":
            got.append(sim.Round(ev["t_in"], ev["t_out"], ev["side"], ev["pnl_bps"], ev["reason"]))
            assert ev["usd"] == ev["pnl_bps"] / 1e4 * P.notional
    assert len(want) >= 4 and {r.reason for r in want} >= {"revert", "stop"}
    assert got == want


def test_a_quote_counts_only_while_the_venue_confirmed_it_recently():
    book = ([("99.99", "10")], [(100.01, 10.0)])                # arcus sends strings, lighter floats
    assert live.quote_of((800, *book), P) == (99.99, 100.01, 99.99, 100.01)
    assert live.quote_of((P.max_age_ms, *book), P) is not None
    assert live.quote_of((5000, *book), P) is None      # 5s stale: no tick, so nothing opens
    assert live.quote_of((-1, *book), P) is None and live.quote_of(None, P) is None


def test_a_stale_leg_blocks_the_open_it_would_have_made():
    qa, qb = quotes()
    pair = live.Pair(5.0, 2.0, P)
    opened = None
    for t in range(1000, 1600):
        ev = pair.step(t, qa.get(t), qb.get(t))
        if ev and ev["kind"] == "open":
            opened = t
            break
    assert opened is not None
    pair = live.Pair(5.0, 2.0, P)
    for t in range(1000, 1600):
        stale = opened - 1 <= t <= opened                # the decision tick and the fill tick
        ev = pair.step(t, None if stale else qa.get(t), qb.get(t))
        assert not (ev and ev["kind"] == "open" and ev["t"] == opened)


def test_a_decision_expires_when_the_next_book_is_too_far_away():
    qa, qb = quotes()
    pair = live.Pair(5.0, 2.0, P)
    for t in range(1000, 1600):
        ev = pair.step(t, qa.get(t), qb.get(t))
        if ev and ev["kind"] == "open":
            decided = ev["decided_t"]
            break
    max_gap = (P.lag + 2) * P.interval
    for hole_end, acts in ((decided + max_gap, False), (decided + max_gap - 1, True)):
        pair, opened = live.Pair(5.0, 2.0, P), False
        for t in range(1000, 1600):
            hole = decided < t <= hole_end                     # next book lands max_gap + 1 / max_gap later
            ev = pair.step(t, None if hole else qa.get(t), None if hole else qb.get(t))
            opened |= bool(ev and ev["kind"] == "open" and ev["decided_t"] == decided)
        assert opened is acts


def test_warmup_reads_only_the_collectors_fresh_ticks_strictly_inside_the_range(tmp_path):
    import os
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
    import xlive
    from entropy_arb.cross import store
    from entropy_arb.cross.symbols import Market
    a, b = Market("arcus", "ANT", "ANT-USD"), Market("lighter", "ANT", "88")
    T = 1796140800
    for t in range(T, T + 6):
        age_a = 5000 if t == T + 3 else 200                          # a stale arcus book
        store.append(tmp_path, t, [(a.id, age_a, [(100.0, 10.0)], [(100.02, 10.0)]),
                                   (b.id, 100, [(99.99, 10.0)], [(100.01, 10.0)])])
    pair = live.Pair(5.0, 2.0, P)
    assert xlive.warm(pair, tmp_path, a, b, T, T + 5) == (3, T + 4)  # T+1, T+2, T+4
    assert len(pair.center) == 3
    assert xlive.warm(pair, tmp_path, a, b, T + 4, T + 6) == (1, T + 5)
    assert xlive.warm(pair, tmp_path, a, b, T + 5, T + 6) == (0, T + 5)
