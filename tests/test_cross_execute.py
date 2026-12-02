import asyncio

import pytest

from entropy_arb.book import floor_step
from entropy_arb.cross import execute
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, RATE_LIMITED, UNKNOWN, MarketMeta, OrderStatus,
                                     VenueError, VenueRejected)

LIGHTER = MarketMeta(qty_step=0.0001, min_notional=10.0, price_tick=0.001, min_qty=0.1)
ARCUS = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.001)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, sec: float) -> None:
        self.t += sec


class FakeVenue:
    """Scripted IOC venue: each place() takes the next step of the script.

    ("fill", share, delay)  fills `share` of the order at its limit after `delay` seconds
    ("reject",)             VenueRejected: certainly not placed
    ("rate",)               RATE_LIMITED: certainly not placed
    ("hang",)               accepted, but the venue never reports a final state
    ("lost", share)         fills `share`, but place() raises VenueError (the answer was lost)
    ("late", delay, n)      place() takes `delay` seconds, the order shows after `n` queries; full fill
    `query_errors` queries raise VenueError first; `reports_avg` False: no average (arcus)
    """

    def __init__(self, name: str, meta: MarketMeta, clock: Clock, script=()) -> None:
        self.name, self.m, self.clock, self.script = name, meta, clock, list(script)
        self.orders: dict = {}
        self.placed: list = []
        self.query_errors, self.reports_avg, self.hidden = 0, True, {}

    def meta(self, market):
        return self.m

    async def place(self, req):
        self.placed.append(req)
        step = self.script.pop(0) if self.script else ("fill", 1.0, 0.0)
        if step[0] == "reject":
            raise VenueRejected("refused")
        if step[0] == "rate":
            return RATE_LIMITED
        if step[0] in ("fill", "lost", "late"):
            share = 1.0 if step[0] == "late" else step[1]
            self.clock.t += {"fill": step[-1], "lost": 0.0, "late": step[1]}[step[0]]
            got = floor_step(req.qty * share, self.m.qty_step)
            self.orders[req.coid] = OrderStatus(req.coid, FILLED if share >= 1 else CANCELED, got,
                                                req.px if got and self.reports_avg else None)
            if step[0] == "late":
                self.hidden[req.coid] = step[2]
        if step[0] == "lost":
            raise VenueError("timeout")
        if step[0] == "late":
            return UNKNOWN
        return ACCEPTED

    async def query_order(self, coid):
        if self.query_errors:
            self.query_errors -= 1
            raise VenueError("query failed")
        if self.hidden.get(coid):
            self.hidden[coid] -= 1
            return None
        return self.orders.get(coid)


def executor(tmp_path, first_script=(), second_script=()):
    clock = Clock()
    lighter = FakeVenue("lighter", LIGHTER, clock, first_script)
    arcus = FakeVenue("arcus", ARCUS, clock, second_script)
    ledger = Ledger(str(tmp_path / "x.sqlite"))
    ex = execute.Executor(execute.Leg(lighter, "ANT"), execute.Leg(arcus, "ANT-USD"), ledger, "t",
                          clock=clock, sleep=clock.sleep, wall=clock)
    return ex, lighter, arcus, ledger


def run(coro):
    return asyncio.run(coro)


def test_size_lands_on_both_grids_and_respects_both_minimums():
    assert execute.size(500.0, 108.7654, LIGHTER, ARCUS) == 4.597        # arcus' 0.001 grid is the coarser
    assert execute.size(9.5, 10.0, LIGHTER, ARCUS) == 0.0                # 0.95 clears 0.1, $9.5 is under $10
    assert execute.size(12.0, 200.0, LIGHTER, ARCUS) == 0.0              # 0.06 under lighter's 0.1 minimum


def test_nothing_filled_on_the_first_leg_opens_nothing(tmp_path):
    ex, lighter, arcus, ledger = executor(tmp_path, first_script=[("fill", 0.0, 0.0)])
    assert run(ex.open("buy", "sell", 4.597, 100.0, 100.5)) is None
    assert arcus.placed == []
    (leg,) = ledger.events("leg")
    assert leg["filled"] == 0.0 and leg["why"] == "open" and leg["venue"] == "lighter"


def test_the_second_leg_follows_what_the_first_actually_filled(tmp_path):
    ex, lighter, arcus, ledger = executor(tmp_path, first_script=[("fill", 0.5, 0.3)])
    got = run(ex.open("buy", "sell", 4.0, 100.0, 100.5))
    assert got == execute.Legs(2.0, lighter.placed[0].px, 2.0, arcus.placed[0].px)
    assert lighter.placed[0].px == 100.03 and not lighter.placed[0].post_only    # IOC, +3bp cap
    assert arcus.placed[0].side == "sell" and arcus.placed[0].qty == 2.0 and arcus.placed[0].px == 100.4  # -10bp
    first, second = ledger.events("leg")
    assert (first["coid"], first["px"], first["filled"], first["avg_px"]) == (
        lighter.placed[0].coid, 100.03, 2.0, 100.03)
    assert first["ms"] == 300 and second["ms"] == 0


def test_a_refused_hedge_widens_then_flattens_the_first_leg_and_halts(tmp_path):
    ex, lighter, arcus, ledger = executor(tmp_path, second_script=[("reject",)] * 4)
    with pytest.raises(execute.Halt):
        run(ex.open("buy", "sell", 4.0, 100.0, 100.5))
    assert [round((100.5 - o.px) / 100.5 * 1e4) for o in arcus.placed] == [10, 15, 20, 25]
    flat = lighter.placed[-1]
    assert (flat.side, flat.qty, flat.reduce_only) == ("sell", 4.0, True)
    assert ledger.events("leg")[-1]["why"] == "flatten"


def test_the_hedge_gives_up_after_its_window_even_with_retries_left(tmp_path):
    slow = [("fill", 0.0, 1.5)] * 4                                    # each try takes 1.5s, fills nothing
    ex, lighter, arcus, _ = executor(tmp_path, second_script=slow)
    with pytest.raises(execute.Halt):
        run(ex.open("buy", "sell", 4.0, 100.0, 100.5))
    assert len(arcus.placed) == 2


def test_a_rate_limited_hedge_is_retried(tmp_path):
    ex, lighter, arcus, _ = executor(tmp_path, second_script=[("rate",), ("fill", 1.0, 0.0)])
    assert run(ex.open("sell", "buy", 4.0, 100.0, 100.5)) == execute.Legs(4.0, 99.97, 4.0, arcus.placed[1].px)
    assert len(arcus.placed) == 2 and len(lighter.placed) == 1


def test_a_leg_whose_outcome_never_settles_halts(tmp_path):
    ex, lighter, arcus, _ = executor(tmp_path, first_script=[("hang",)])
    with pytest.raises(execute.Halt):
        run(ex.open("buy", "sell", 4.0, 100.0, 100.5))
    assert arcus.placed == []


def test_a_hedge_whose_answer_was_lost_is_found_by_query_not_sent_again(tmp_path):
    ex, lighter, arcus, ledger = executor(tmp_path, second_script=[("lost", 1.0)])
    assert run(ex.open("buy", "sell", 4.0, 100.0, 100.5)).q2 == 4.0
    assert len(arcus.placed) == 1 and ledger.events("leg")[1]["error"] == "timeout"


def test_failed_queries_are_asked_again_until_the_order_settles(tmp_path):
    ex, lighter, arcus, _ = executor(tmp_path)
    lighter.query_errors = 3
    assert run(ex.open("buy", "sell", 4.0, 100.0, 100.5)).q1 == 4.0


def test_the_settle_window_starts_when_place_returns(tmp_path):
    ex, lighter, arcus, _ = executor(tmp_path, first_script=[("late", 8.0, 3)])   # lighter waits up to 10s
    assert run(ex.open("buy", "sell", 4.0, 100.0, 100.5)).q1 == 4.0


def test_a_venue_without_an_average_is_booked_at_the_limit_and_flagged(tmp_path):
    ex, lighter, arcus, ledger = executor(tmp_path)
    arcus.reports_avg = False
    got = run(ex.open("buy", "sell", 4.0, 100.0, 100.5))
    first, second = ledger.events("leg")
    assert got.p2 == second["avg_px"] == arcus.placed[0].px and second["avg_est"] is True
    assert first["avg_est"] is False


def test_sub_step_residue_from_the_coarser_grid_is_not_a_failed_hedge(tmp_path):
    ex, lighter, arcus, _ = executor(tmp_path)
    got = run(ex.open("buy", "sell", 4.0003, 100.0, 100.5))             # arcus can only take 4.000
    assert (got.q1, got.q2) == (4.0003, 4.0) and len(lighter.placed) == 1


def test_close_goes_first_leg_first_and_a_partial_close_leaves_the_rest(tmp_path):
    ex, lighter, arcus, _ = executor(tmp_path, first_script=[("fill", 0.25, 0.0)])
    got = run(ex.close("sell", "buy", 4.0, 100.0, 100.5))
    assert got.q1 == 1.0 and got.q2 == 1.0                              # the caller keeps closing 3.0
    assert lighter.placed[0].reduce_only and arcus.placed[0].reduce_only
    assert (lighter.placed[0].side, arcus.placed[0].side, arcus.placed[0].qty) == ("sell", "buy", 1.0)


def test_a_close_the_second_leg_cannot_follow_halts(tmp_path):
    ex, lighter, arcus, _ = executor(tmp_path, second_script=[("reject",)] * 4)
    with pytest.raises(execute.Halt, match="unhedged"):
        run(ex.close("sell", "buy", 4.0, 100.0, 100.5))


def trader(tmp_path):
    from entropy_arb.cross import live
    from test_cross_live import P
    ex, lighter, arcus, ledger = executor(tmp_path)
    pair = live.Pair(5.0, 2.0, P)
    return execute.Trader(pair, ex, first_is_a=False, ledger=ledger, market="ANT", notional=P.notional,
                          clock=ex.clock, wall=ex.clock), lighter, arcus, ledger


def drive(tr, until, start=1000, stop=1600):
    from test_cross_live import quotes
    qa, qb = quotes()
    for t in range(start, stop):
        tr.ex.clock.t = float(t)
        run(tr.tick(t, qa.get(t), qb.get(t)))
        if until(tr):
            return t
    raise AssertionError("condition never met")


def test_trader_opens_on_lighter_first_and_books_the_actual_fills(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    drive(tr, lambda tr: tr.q1 > 0)
    (op,) = ledger.events("open")
    side = op["side"]
    assert lighter.placed[0].side == ("buy" if side < 0 else "sell")      # B leg: long B when short A
    assert arcus.placed[0].side == ("sell" if side < 0 else "buy")
    assert (op["ea"], op["eb"]) == (arcus.placed[0].px, lighter.placed[0].px)  # fake fills at the limit
    assert op["q1"] == op["q2"] == tr.q1 == tr.q2 > 0
    from test_cross_live import quotes
    from entropy_arb.cross import sim
    qa, qb = quotes()
    mid, sell, buy = sim.tick_spreads(qa[op["decided_t"]], qb[op["decided_t"]])
    assert op["edge_bps"] == pytest.approx(abs(mid - op["center"]) - (buy - sell) - 2.0)
    ref = ledger.events("leg")[0]["ref_px"]
    slip = abs(op["eb"] / ref - 1) * 1e4                                 # 3bp cap, then the tick
    assert op["edge_filled_bps"] == pytest.approx(op["edge_bps"] - slip) and op["degraded"] is False


def test_an_open_whose_first_leg_slipped_past_the_edge_is_flagged_degraded(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    tr.ex.FIRST_CAP_BPS = 100.0                                          # fills 100bp through: more than the edge
    drive(tr, lambda tr: tr.q1 > 0)
    (op,) = ledger.events("open")
    assert op["edge_filled_bps"] < tr.pair.rule.entry_bps < op["edge_bps"] and op["degraded"] is True


def test_an_open_too_small_or_unfilled_books_nothing(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    tr.notional = 5.0                                                    # under lighter's $10
    t = drive(tr, lambda tr: bool(ledger.events("skip")))
    assert lighter.placed == [] and tr.q1 == 0
    tr.notional, lighter.script = 500.0, [("fill", 0.0, 0.0)]
    drive(tr, lambda tr: bool(ledger.events("no_fill")), start=t + 1)
    assert len(lighter.placed) == 1 and arcus.placed == [] and tr.q1 == 0 and ledger.events("open") == []


def test_a_partial_close_keeps_closing_each_tick_and_alerts_after_a_minute(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    t0 = drive(tr, lambda tr: tr.q1 > 0)
    held = tr.q1
    lighter.script = [("fill", 0.25, 0.0)] + [("fill", 0.0, 0.0)] * 200 + [("fill", 1.0, 0.0)]
    drive(tr, lambda tr: tr.closing is not None, start=t0 + 1)
    assert tr.q1 == floor_step(held - floor_step(held * 0.25, LIGHTER.qty_step), LIGHTER.qty_step)
    t1 = drive(tr, lambda tr: bool(ledger.events("alert")), start=int(tr.ex.clock.t) + 1)
    drive(tr, lambda tr: tr.ex.clock.t >= t1 + 5, start=t1 + 1)          # still closing: no second alert
    assert tr.closing is not None and ledger.events("round") == []
    assert ledger.events("alert")[0]["closing_sec"] > 60
    tr.ex.first.venue.script = [("fill", 1.0, 0.0)]
    drive(tr, lambda tr: tr.closing is None, start=int(tr.ex.clock.t) + 1)
    (rnd,) = ledger.events("round")
    assert rnd["q1"] == held and tr.q1 == 0 and len(ledger.events("alert")) == 1
    assert rnd["usd"] == pytest.approx(rnd["pnl_bps"] / 1e4 * held * tr.pair.eb)   # filled, not configured


def test_a_halt_is_logged_with_what_is_held_then_raised(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    arcus.script = [("reject",)] * 4
    with pytest.raises(execute.Halt):
        drive(tr, lambda tr: False)
    (h,) = ledger.events("halt")
    assert "flattened" in h["reason"] and h["state"]["side"] == 0


def xlive():
    import os
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
    import xlive
    return xlive


@pytest.mark.parametrize("mode, paper, confirm, ok", [
    ("paper", True, False, True), ("live", False, True, True), ("paper", True, True, False),
    ("live", False, False, False), ("live", True, True, False), ("paper", False, True, False),
    ("paper", False, False, False), (None, True, False, False), (None, False, True, False)])
def test_real_orders_need_both_mode_live_and_the_confirm_flag(mode, paper, confirm, ok):
    import argparse
    args = argparse.Namespace(paper=paper, confirm_live=confirm)
    if ok:
        xlive().check_mode({"mode": mode}, args)
    else:
        with pytest.raises(SystemExit):
            xlive().check_mode({"mode": mode}, args)


def test_live_refuses_to_start_with_a_position_on_either_venue(tmp_path):
    ex, lighter, arcus, _ = executor(tmp_path)

    async def position(held):
        return held
    for held in ((0.0, 0.0), (0.0, -1.5), (2.0, 0.0)):
        lighter.position = lambda market, h=held[0]: position(h)
        arcus.position = lambda market, h=held[1]: position(h)
        if held == (0.0, 0.0):
            run(xlive().require_flat(ex.first, ex.second))
        else:
            with pytest.raises(SystemExit, match="flatten"):
                run(xlive().require_flat(ex.first, ex.second))
