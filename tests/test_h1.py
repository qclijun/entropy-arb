"""H1 layer: quotes from fair value, hedge beyond the limit after the Lighter delay, six-way split sums."""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.cross.arcus_l2 import Event, Rebuilder  # noqa: E402
from entropy_arb.cross.h1 import LighterTops, Params, run_all  # noqa: E402

T0 = int(datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc).timestamp() * 1e6)   # 10:00 ET, Wednesday


def book(rb, seq, ts, bids=(), asks=()):
    c = {"bids": [list(x) for x in bids], "asks": [list(x) for x in asks], "lastSequenceId": seq, "timestamp": ts}
    (rb.on_snapshot if seq == 1 else rb.on_delta)(c)
    return Event(0, ts, "book", seq, c), rb


def trade(rb, ts, side, px, sz):
    return Event(0, ts, "trade", None, [{"side": side, "price": str(px), "size": str(sz)}]), rb


def test_fill_then_hedge_and_split_sums(tmp_path):
    lt_csv = tmp_path / "lighter.ANT.csv"
    lt_csv.write_text("recv_ms,srv_ms,bid,bid_sz,ask,ask_sz\n"
                      f"0,{T0 // 1000 - 1000},99.99,10,100.01,10\n")
    lt = LighterTops([str(lt_csv)])
    rb = Rebuilder("ANT-USD")
    evs = [book(rb, 1, T0, [("99.99", "1")], [("100.01", "1")]),
           book(rb, 2, T0 + 1_000, [("99.99", "1")], [("100.01", "1")])]
    p = Params(latency_us=100, queue="averse", k=0.0, quote_usd=3000, limit_usd=2000, target_usd=1000)
    # first pass places quotes; then a taker sells through our bid
    evs.append(trade(rb, T0 + 2_000, "SELL", 99.98, 100))
    evs.append(book(rb, 3, T0 + 400_000, [("99.99", "1")], [("100.01", "1")]))    # past the 300 ms hedge delay
    runs, end = run_all(evs, [p], lt)
    r = runs[0]
    assert r.sim.fills and r.hedges, "filled on Arcus and hedged on Lighter"
    _, q, px, _ = r.hedges[0]
    assert q < 0 and px == 99.99                                  # sold on Lighter at the bid
    s = r.split(end, lt)
    parts = ("spread", "adverse", "fees", "funding", "hedge", "inventory")
    assert abs(sum(s[k] for k in parts) - s["total"]) < 1e-9
    assert s["hedge"] < 0                                         # crossing Lighter costs half its spread


def test_hedge_takes_only_lighter_top_size_per_frame(tmp_path):
    lt_csv = tmp_path / "lighter.ANT.csv"
    lt_csv.write_text("recv_ms,srv_ms,bid,bid_sz,ask,ask_sz\n"
                      f"0,{T0 // 1000 - 1000},99.99,5,100.01,10\n"
                      f"0,{T0 // 1000 + 450},99.98,50,100.01,10\n")       # new frame after the first hedge try
    lt = LighterTops([str(lt_csv)])
    rb = Rebuilder("ANT-USD")
    evs = [book(rb, 1, T0, [("99.99", "1")], [("100.01", "1")]),
           book(rb, 2, T0 + 1_000, [("99.99", "1")], [("100.01", "1")]),
           trade(rb, T0 + 2_000, "SELL", 99.98, 100),
           book(rb, 3, T0 + 400_000, [("99.99", "1")], [("100.01", "1")]),   # hedge due: only 5 at the top
           book(rb, 4, T0 + 420_000, [("99.99", "1")], [("100.01", "1")]),   # same frame: nothing left
           book(rb, 5, T0 + 500_000, [("99.99", "1")], [("100.01", "1")])]   # next frame: the rest
    p = Params(latency_us=100, queue="averse", k=0.0, quote_usd=3000, limit_usd=2000, target_usd=1000)
    runs, end = run_all(evs, [p], lt)
    r = runs[0]
    assert len(r.hedges) == 2
    assert r.hedges[0][1:3] == (-5.0, 99.99)                      # capped at the 5 shown
    assert r.hedges[1][1] < 0 and r.hedges[1][2] == 99.98         # rest on the next frame's bid
    assert r.pos_l < -5 and not r.pending_hedge
    s = r.split(end, lt)
    assert s["max_backlog_usd"] > 0 and s["end_unhedged_usd"] == 0


def test_params_sample_seed_wires_sampler_into_sim():
    from entropy_arb.cross.h1 import Run
    p = Params(latency_us=10_000, queue="averse", k=0.0, sample_seed=7)
    r1, r2 = Run(p), Run(p)
    assert r1.sim.sampler is not None
    d1 = [r1.sim.sampler("entry") for _ in range(5)]
    d2 = [r2.sim.sampler("entry") for _ in range(5)]
    assert d1 == d2 and all(v > 0 for v in d1)          # deterministic per seed
    assert any(v != 10_000 for v in d1)                 # actually sampled, not fixed
    assert Run(Params(latency_us=10_000, queue="averse", k=0.0)).sim.sampler is None
