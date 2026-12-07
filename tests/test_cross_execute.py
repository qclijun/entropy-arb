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
        self.free, self.pos, self.fills = 1000.0, 0.0, []       # margin, position(), fetch_fills()

    def meta(self, market):
        return self.m

    async def place(self, req):
        if req.qty <= 0:                         # as lighter: a zero-size reduce-only IOC once closed it all
            raise VenueError(f"non-positive qty {req.qty}")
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

    async def equity(self):
        return (self.free, self.free)

    async def position(self, market):
        return self.pos

    async def fetch_fills(self, market, cursor):
        got, self.fills = self.fills, []
        return got, "c"

    async def query_order(self, coid):
        if self.query_errors:
            self.query_errors -= 1
            raise VenueError("query failed")
        if self.hidden.get(coid):
            self.hidden[coid] -= 1
            return None
        return self.orders.get(coid)


def executor(tmp_path, first_script=(), second_script=(), arcus_first=False):
    clock = Clock()
    lighter = FakeVenue("lighter", LIGHTER, clock, second_script if arcus_first else first_script)
    arcus = FakeVenue("arcus", ARCUS, clock, first_script if arcus_first else second_script)
    ledger = Ledger(str(tmp_path / "x.sqlite"))
    legs = execute.Leg(lighter, "ANT"), execute.Leg(arcus, "ANT-USD")
    ex = execute.Executor(*(legs[::-1] if arcus_first else legs), ledger, "t",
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


def test_a_refused_hedge_widens_each_retry_then_reports_what_it_got(tmp_path):
    ex, lighter, arcus, ledger = executor(tmp_path, second_script=[("reject",)] * 4)
    assert run(ex.open("buy", "sell", 4.0, 100.0, 100.5)) == execute.Legs(4.0, 100.03, 0.0, None)
    assert [round((100.5 - o.px) / 100.5 * 1e4) for o in arcus.placed] == [10, 15, 20, 25]


def test_the_hedge_gives_up_after_its_window_even_with_retries_left(tmp_path):
    slow = [("fill", 0.0, 1.5)] * 4                                    # each try takes 1.5s, fills nothing
    ex, lighter, arcus, _ = executor(tmp_path, second_script=slow)
    assert run(ex.open("buy", "sell", 4.0, 100.0, 100.5)).q2 == 0.0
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


def test_a_close_the_second_leg_cannot_follow_reports_what_each_leg_closed(tmp_path):
    ex, lighter, arcus, _ = executor(tmp_path, second_script=[("reject",)] * 4)
    got = run(ex.close("sell", "buy", 4.0, 100.0, 100.5))
    assert (got.q1, got.q2, len(arcus.placed)) == (4.0, 0.0, 4)


def trader(tmp_path, arcus_first=False):
    from entropy_arb.cross import live
    from test_cross_live import P
    ex, lighter, arcus, ledger = executor(tmp_path, arcus_first=arcus_first)
    pair = live.Pair(5.0, 2.0, P)
    return execute.Trader(pair, ex, first_is_a=arcus_first, ledger=ledger, market="ANT", notional=P.notional,
                          wall=ex.clock), lighter, arcus, ledger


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


def test_trader_on_arcus_first_opens_and_closes_arcus_then_lighter(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path, arcus_first=True)
    t0 = drive(tr, lambda tr: tr.q1 > 0)
    (op,) = ledger.events("open")
    assert [e["venue"] for e in ledger.events("leg")] == ["arcus", "lighter"]
    assert arcus.placed[0].side == ("sell" if op["side"] < 0 else "buy")  # A leg holds `side`
    assert lighter.placed[0].side == ("buy" if op["side"] < 0 else "sell")
    assert (op["ea"], op["eb"]) == (arcus.placed[0].px, lighter.placed[0].px)
    drive(tr, lambda tr: ledger.events("round"), start=t0 + 1)
    assert [e["venue"] for e in ledger.events("leg")[2:4]] == ["arcus", "lighter"]
    assert tr.q1 == tr.q2 == 0.0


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


def test_an_open_the_hedge_refuses_flattens_the_first_leg_halts_and_restarts_flat(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    arcus.script = [("reject",)] * 4
    with pytest.raises(execute.Halt, match="hedged 0.0"):
        drive(tr, lambda tr: False)
    opened, flat = lighter.placed
    assert (flat.side, flat.qty, flat.reduce_only) == ("sell" if opened.side == "buy" else "buy", opened.qty, True)
    (h,) = ledger.events("halt")
    assert h["state"]["side"] == 0 and (h["pos"]["q1"], h["pos"]["q2"]) == (0.0, 0.0)
    assert run(restarted(tmp_path, tr).reconcile()) is None             # venues flat, ledger flat


def test_a_partly_hedged_open_levels_to_the_hedge_halts_and_restarts_holding_it(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    arcus.script = [("fill", 0.5, 0.0)] + [("reject",)] * 3
    with pytest.raises(execute.Halt, match="levelled"):
        t = drive(tr, lambda tr: False)
    opened = lighter.placed[0]
    half = floor_step(arcus.placed[0].qty * 0.5, ARCUS.qty_step)        # arcus floors to its grid
    assert lighter.placed[1].reduce_only and lighter.placed[1].qty == pytest.approx(opened.qty - half)
    h = ledger.events("halt")[0]
    assert h["state"]["side"] != 0 and h["pos"]["q1"] == pytest.approx(half) and h["pos"]["q2"] == half
    lighter.pos, arcus.pos = tr.held()
    new = restarted(tmp_path, tr)
    assert run(new.reconcile()) is None and new.q2 == half
    drive(new, lambda tr: bool(ledger.events("round")), start=int(tr.ex.clock.t) + 1)
    assert ledger.events("round")[0]["q2"] == half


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


def restarted(tmp_path, tr):
    """A new process on the same ledger and venues: fresh pair, position from the ledger."""
    from entropy_arb.cross import live
    from test_cross_live import P
    ex = execute.Executor(tr.ex.first, tr.ex.second, tr.ledger, "t2", clock=tr.ex.clock, sleep=tr.ex.sleep,
                          wall=tr.ex.clock)
    new = execute.Trader(live.Pair(5.0, 2.0, P), ex, first_is_a=False, ledger=tr.ledger, market="ANT",
                         notional=P.notional, wall=ex.clock)
    new.restore()
    return new


def test_a_restart_with_a_position_reconciles_then_closes_it_by_the_rule(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    t0 = drive(tr, lambda tr: tr.q1 > 0)
    lighter.pos, arcus.pos = tr.held()
    assert lighter.pos == (tr.q1 if lighter.placed[0].side == "buy" else -tr.q1)   # what the orders did
    assert arcus.pos == (tr.q2 if arcus.placed[0].side == "buy" else -tr.q2)
    new = restarted(tmp_path, tr)
    assert (new.q1, new.q2, new.pair.rule.state(), new.pair.eb) == (tr.q1, tr.q2, tr.pair.rule.state(), tr.pair.eb)
    assert run(new.reconcile()) is None
    drive(new, lambda tr: bool(ledger.events("round")), start=t0 + 1)
    assert new.q1 == 0 and ledger.events("round")[0]["t_in"] == tr.pair.rule.t_in


def test_a_restart_refuses_when_a_venue_disagrees_with_the_ledger(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    assert run(tr.reconcile()) is None                                   # flat and flat
    arcus.pos = -1.5
    assert "arcus" in run(tr.reconcile()) and "lighter" not in run(tr.reconcile())
    drive(tr, lambda tr: tr.q1 > 0)
    lighter.pos, arcus.pos = tr.held()
    lighter.pos += 0.0002                                                # two lighter steps off
    assert "lighter" in run(restarted(tmp_path, tr).reconcile())
    lighter.pos -= 0.0002 - 0.00004                                      # float noise under half a step
    assert run(restarted(tmp_path, tr).reconcile()) is None


def test_a_partly_closed_position_resumes_closing_after_a_restart(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    t0 = drive(tr, lambda tr: tr.q1 > 0)
    held = tr.q1
    lighter.script = [("fill", 0.5, 0.0)] + [("fill", 0.0, 0.0)] * 300
    t1 = drive(tr, lambda tr: tr.closing is not None, start=t0 + 1)
    new = restarted(tmp_path, tr)
    assert new.closing == tr.closing and new.q1 == tr.q1 < held
    lighter.script = []
    drive(new, lambda tr: tr.closing is None, start=t1 + 1)
    (rnd,) = ledger.events("round")
    assert rnd["q1"] == held


def blocked_at_first_signal(tmp_path, setup):
    tr, lighter, arcus, ledger = trader(tmp_path)
    setup(tr, lighter, ledger)
    drive(tr, lambda tr: bool(ledger.events("block")), stop=1200)
    drive(tr, lambda tr: False if tr.ex.clock.t < 1199 else True, start=int(tr.ex.clock.t) + 1, stop=1200)
    return tr, lighter, ledger


def test_no_opens_after_three_consecutive_venue_errors_until_a_restart(tmp_path):
    def setup(tr, lighter, ledger):
        tr.ex.errors = 3
    tr, lighter, ledger = blocked_at_first_signal(tmp_path, setup)
    assert lighter.placed == [] and len(ledger.events("block")) == 1
    assert "errors" in ledger.events("block")[0]["why"]
    tr.ex.errors = 0                                                     # sticky
    drive(tr, lambda tr: False if tr.ex.clock.t < 1300 else True, start=1200, stop=1301)
    assert lighter.placed == []


def test_venue_errors_count_consecutively_and_a_clean_order_resets_them(tmp_path):
    ex, lighter, arcus, _ = executor(tmp_path, second_script=[("reject",), ("rate",), ("lost", 1.0), ("fill", 0.0, 0)])
    counts = []
    for _ in range(4):
        run(ex.ioc(ex.second, "sell", 1.0, 100.0, 10.0, "open"))
        counts.append(ex.errors)
    assert counts == [1, 2, 3, 0]                                        # an unfilled clean IOC is no error


def test_no_opens_while_today_lost_more_than_ten_dollars(tmp_path):
    def setup(tr, lighter, ledger):
        ledger.append("round", ts=tr.ex.clock() - 86400, usd=-50.0)     # yesterday: does not count
        ledger.append("round", ts=tr.ex.clock(), usd=-6.0, paper=True)   # paper: does not count
        ledger.append("round", ts=tr.ex.clock(), usd=-10.5)
    tr, lighter, ledger = blocked_at_first_signal(tmp_path, setup)
    assert lighter.placed == [] and ledger.events("block")[0]["why"] == "day loss $10.50"


def test_a_loss_of_exactly_ten_dollars_still_opens(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    ledger.append("round", ts=tr.ex.clock(), usd=-10.0)
    drive(tr, lambda tr: tr.q1 > 0)


def test_no_opens_while_either_venue_has_under_half_the_notional_free_margin(tmp_path):
    def setup(tr, lighter, ledger):
        tr.ex.second.venue.free = 249.0
    tr, lighter, ledger = blocked_at_first_signal(tmp_path, setup)
    assert lighter.placed == [] and ledger.events("block")[0]["why"] == "free margin $249"
    tr.ex.second.venue.free = 250.0
    drive(tr, lambda tr: tr.q1 > 0, start=1200)


def test_the_margin_floor_is_half_the_notional(tmp_path):
    def setup(tr, lighter, ledger):
        tr.notional, tr.ex.first.venue.free = 20.0, 9.0
    tr, lighter, ledger = blocked_at_first_signal(tmp_path, setup)
    assert lighter.placed == [] and ledger.events("block")[0]["why"] == "free margin $9"
    tr.ex.first.venue.free = 10.0
    drive(tr, lambda tr: tr.q1 > 0, start=1200)


def test_a_first_leg_fill_under_the_second_venues_minimum_is_not_followed(tmp_path):
    ex, lighter, arcus, ledger = executor(tmp_path, first_script=[("fill", 0.015, 0.0)], arcus_first=True)
    got = run(ex.open("buy", "sell", 4.597, 100.0, 100.5))
    assert (got.q1, got.q2, lighter.placed) == (0.068, 0.0, [])         # 0.068 under lighter's 0.1: never sent


def test_an_ioc_under_the_venue_minimum_halts_instead_of_being_sent(tmp_path):
    ex, lighter, arcus, ledger = executor(tmp_path, arcus_first=True)
    with pytest.raises(execute.Halt, match="under the venue minimum"):
        run(ex.flatten(ex.first, "sell", 0.03, 100.0))                 # $3 under arcus' $5
    assert arcus.placed == []


def test_legs_apart_by_more_than_a_step_are_levelled_on_the_longer_leg(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    t0 = drive(tr, lambda tr: tr.q1 > 0)
    held = tr.q1
    tr.q2 = held - 1.0                                                   # e.g. restored after a close halt
    n = len(lighter.placed)
    run(tr.tick(t0 + 1, *[q.get(t0 + 1) for q in __import__("test_cross_live").quotes()]))
    flat = lighter.placed[n]
    assert flat.reduce_only and flat.qty == 1.0 and len(lighter.placed) == n + 1 and arcus.placed[1:] == []
    assert tr.q1 == tr.q2 == held - 1.0 and ledger.events("level")[0]["done"] == 1.0


def test_a_close_halt_residue_is_flattened_and_the_round_finished_after_restart(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    t0 = drive(tr, lambda tr: tr.q1 > 0)
    held = tr.q1
    arcus.script = [("reject",)] * 5                                    # the close's 4 tries, then the level
    with pytest.raises(execute.Halt, match="levelling"):
        drive(tr, lambda tr: False, start=t0 + 1)                       # first leg closed, second refused
    close_try, level = ledger.events("leg")[-2:]
    assert close_try["why"] == "close" and level["why"] == "flatten"
    assert ledger.events("halt")[0]["t"] == int(close_try["ts"])        # levelled on the close's own tick
    lighter.pos, arcus.pos = tr.held()
    new = restarted(tmp_path, tr)
    assert run(new.reconcile()) is None and new.q1 == 0 and new.q2 == held
    t = int(tr.ex.clock.t) + 1
    drive(new, lambda tr: tr.closing is None, start=t)
    assert arcus.placed[-1].reduce_only and arcus.placed[-1].qty == held
    (rnd,) = ledger.events("round")
    assert rnd["q2"] == held and new.q2 == 0


def test_a_level_that_does_not_fill_halts(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    t0 = drive(tr, lambda tr: tr.q1 > 0)
    tr.q2 = tr.q1 - 1.0
    lighter.script = [("fill", 0.0, 0.0)]
    with pytest.raises(execute.Halt, match="levelling"):
        drive(tr, lambda tr: False, start=t0 + 1)


def test_a_fill_check_mismatch_halts_on_the_next_tick(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    tr.halt_reason = "arcus x-1: venue fills 1.0, booked 2.0"
    with pytest.raises(execute.Halt):
        drive(tr, lambda tr: False)
    assert ledger.events("halt")[0]["reason"].startswith("arcus x-1")


def test_the_fill_check_compares_venue_fills_with_what_was_booked(tmp_path):
    from entropy_arb.maker.venue import Fill
    ex, lighter, arcus, ledger = executor(tmp_path)
    fc = execute.FillCheck((ex.first, ex.second), ledger, wall=ex.clock)
    run(ex.open("buy", "sell", 4.0, 100.0, 100.5))
    l1, a1 = (e["coid"] for e in ledger.events("leg"))
    lighter.fills = [Fill("f1", l1, "ANT", "buy", 100.03, 4.0, ex.clock(), fee=0.01)]
    arcus.fills = [Fill("f2", a1, "ANT-USD", "sell", 100.45, 3.0, ex.clock())]
    assert run(fc.poll()) is None                                        # inside the grace period
    ex.clock.t += execute.FillCheck.GRACE_SEC
    assert run(fc.poll()) == f"arcus {a1}: venue fills 3.0, booked 4.0"
    arcus.fills = [Fill("f3", a1, "ANT-USD", "sell", 100.40, 1.0, ex.clock()),
                   Fill("f2", a1, "ANT-USD", "sell", 100.45, 3.0, ex.clock())]   # f2 again: booked once
    assert run(fc.poll()) is None
    assert [e["fee"] for e in ledger.events("fill")][0] == 0.01 and len(ledger.events("fill")) == 3


def test_xlive_resumes_only_when_the_venues_agree_and_have_margin(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    t0 = drive(tr, lambda tr: tr.q1 > 0)
    lighter.pos, arcus.pos = tr.held()
    new = restarted(tmp_path, tr)
    new.q1 = new.q2 = 0.0                                                # resume() restores them
    run(xlive().resume(new))
    assert new.q1 == tr.q1
    arcus.pos = 0.0
    with pytest.raises(SystemExit, match="disagree"):
        run(xlive().resume(restarted(tmp_path, tr)))
    arcus.pos = tr.held()[1]
    lighter.free = 100.0
    with pytest.raises(SystemExit, match="margin"):
        run(xlive().resume(restarted(tmp_path, tr)))


def test_the_fill_check_skips_orders_sent_before_it_started(tmp_path):
    ex, lighter, arcus, ledger = executor(tmp_path)
    run(ex.open("buy", "sell", 4.0, 100.0, 100.5))                      # a previous run's orders
    fc = execute.FillCheck((ex.first, ex.second), ledger, wall=ex.clock)
    ex.clock.t += execute.FillCheck.GRACE_SEC
    assert run(fc.poll()) is None                                        # their fills predate the cursor


@pytest.mark.parametrize("first_is_a, side, want", [
    (True, -1, (-2.0, 3.0)), (True, 1, (2.0, -3.0)), (False, -1, (2.0, -3.0)), (False, 1, (-2.0, 3.0))])
def test_held_signs_follow_the_pair_side_and_which_leg_goes_first(tmp_path, first_is_a, side, want):
    tr = trader(tmp_path)[0]
    tr.first_is_a, tr.q1, tr.q2 = first_is_a, 2.0, 3.0
    tr.pair.rule.side = side                                             # -1: short A, long B
    assert tr.held() == want


def test_a_margin_the_venue_cannot_report_blocks_opens_and_is_asked_again_after_10s(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    asked = []

    async def broken():
        asked.append(tr.ex.clock())
        raise VenueError("equity: 502")
    arcus.equity = broken
    drive(tr, lambda tr: len(asked) == 2, stop=1600)
    (b,) = ledger.events("block")
    assert b["why"] == "free margin unknown: equity: 502" and lighter.placed == []
    assert asked[1] - asked[0] >= execute.Trader.MARGIN_RETRY_SEC


def test_a_venue_with_no_account_counts_as_no_margin(tmp_path):
    def setup(tr, lighter, ledger):
        async def none():
            return None
        lighter.equity = none
    tr, lighter, ledger = blocked_at_first_signal(tmp_path, setup)
    assert ledger.events("block")[0]["why"] == "free margin $0"


class Polls:
    def __init__(self, *results):
        self.results = list(results)

    async def poll(self):
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.mark.parametrize("results, halt", [
    ((None, "arcus x: venue fills 1, booked 2"), "fill check: arcus x: venue fills 1, booked 2"),
    ((VenueError("502"), "lighter y: venue fills 0, booked 1"), "fill check: lighter y: venue fills 0, booked 1"),
    ((KeyError("timestamp"),), "fill check failed: KeyError('timestamp')")])
def test_the_fill_check_loop_halts_the_trader_on_a_mismatch_or_a_broken_check(tmp_path, results, halt):
    tr = trader(tmp_path)[0]

    async def go():
        await asyncio.wait_for(xlive().check_fills(Polls(*results), tr, asyncio.Event(), every=0.001), 5)
    run(go())
    assert tr.halt_reason == halt


def test_flatten_closes_the_whole_position_in_b_order_whatever_the_rule_says(tmp_path):
    tr, lighter, arcus, ledger = trader(tmp_path)
    tr.close_all("flatten")
    assert tr.closing is None                                            # flat: nothing to close
    t0 = drive(tr, lambda tr: tr.q1 > 0)
    held, n = tr.q1, len(lighter.placed)
    tr.close_all("flatten")
    drive(tr, lambda tr: tr.closing is None, start=t0 + 1)
    (rnd,) = ledger.events("round")
    assert rnd["reason"] == "flatten" and rnd["q1"] == held and rnd["t_out"] == t0 + 1
    assert lighter.placed[n].reduce_only and arcus.placed[-1].reduce_only


def test_live_and_paper_default_to_separate_ledgers():
    paper = xlive().default_ledger({"symbol": "ANT", "mode": "paper"})
    assert paper.name == "ANT.sqlite"                                    # gate ② reads this one
    assert xlive().default_ledger({"symbol": "ANT", "mode": "live"}).name == "ANT-live.sqlite"
