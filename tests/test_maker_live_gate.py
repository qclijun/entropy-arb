"""Spec 7.1 gates 2 and 3 (ticket 16), exercised on the simulator and with fakes.

A dry run proves the harness end to end without credentials or orders: the
startup sequence, the close target and the Lighter $10 round trip run against
`SimVenue`; the two venue-only behaviours (post-only rejection and the dead-man
switch) report SKIP. Those two branches are covered here with a fake venue, so
a gate that should fail does fail. The failure paths are driven by feeding the
harness a ledger that disagrees with the venue, an empty book and a thin top.
"""
import asyncio
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.maker import live_gate  # noqa: E402
from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.live_gate import FAIL, PASS, SKIP, GateReport  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, REJECTED_POST_ONLY,  # noqa: E402
                                     Fill, MarketMeta, OrderStatus)
from entropy_arb.maker.venue_ondo import OndoCredentials  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
MARKET, HEDGE = "SNDK-USD.P", "SNDK"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def cfg():
    loaded, _ = load_maker_config(os.path.join(ROOT, "maker.example.yaml"))
    return loaded


async def noop(_seconds):
    return None


def sim(cfg, market, meta_key, name, price=1000.0, top=1e6):
    venue = live_gate._sim_venue(market, cfg[meta_key], name, price)
    venue.set_top(market, bid=price * (1 - 1e-4), ask=price * (1 + 1e-4), notional=top,
                  ts=time.time())
    return venue


def ondo_pair(cfg):
    return (sim(cfg, MARKET, "sim", "ondo"), sim(cfg, HEDGE, "sim_hedge", "lighter"))


def by_name(checks):
    return {check.name: check for check in checks}


class FakeVenue:
    """A book plus the two venue-only answers; no core, no scheduler."""

    kind, name = "ondo", "fake"

    def __init__(self, result=ACCEPTED, state=CANCELED, two_sided=True):
        self.result, self.state, self.placed, self.cancelled = result, state, [], []
        self._book = OrderBook()
        self._book.bids = {999.9: 1e6}
        self._book.asks = {1000.1: 1e6} if two_sided else {}

    def meta(self, market):
        return MarketMeta(0.001, 10.0, 0.01)

    def book(self, market):
        return self._book

    def disconnected_at(self):
        return None

    def start_tasks(self, stop, notify=None):
        return [asyncio.create_task(asyncio.sleep(60))]

    async def place(self, req):
        self.placed.append(req)
        return self.result

    async def cancel(self, coid):
        self.cancelled.append(coid)
        return True

    async def query_order(self, coid):
        return None if self.state is None else OrderStatus(coid, self.state, 0.0)


# --------------------------------------------------------------- simulator runs

def test_ondo_dry_run_passes_everything_the_simulator_can_prove(cfg):
    ondo, hedge = ondo_pair(cfg)
    ledger = Ledger(":memory:")
    checks = run(live_gate.ondo_sandbox(ondo, hedge, ledger, cfg))
    seen = by_name(checks)
    assert seen["startup"].status == PASS
    assert seen["close-target IOC"].status == PASS
    assert seen["post-only reject"].status == SKIP  # venue-only behaviours
    assert seen["dead-man switch"].status == SKIP
    assert [e["kind"] for e in ledger.events("startup_ok")] == ["startup_ok"]
    assert [e["target"] for e in ledger.events("close_target")] == [0.0]
    assert ledger.inventory(MARKET, ondo.name) == 0
    assert not ledger.events("reconcile_adjust")


def test_ondo_startup_refuses_a_ledger_that_disagrees_with_the_venue(cfg):
    ondo, hedge = ondo_pair(cfg)
    ledger = Ledger(":memory:")
    ledger.book_fill(ondo.name, Fill("f1", "c1", MARKET, "buy", 999.0, 1.0, time.time()))
    checks = run(live_gate.ondo_sandbox(ondo, hedge, ledger, cfg))
    assert [check.name for check in checks] == ["startup"]
    assert checks[0].status == FAIL and "ledger" in checks[0].detail
    assert ledger.events("startup_refused")


def test_close_target_cannot_run_without_a_book(cfg):
    ondo = SimVenue({MARKET: MarketMeta(cfg["sim"]["qty_step"], cfg["sim"]["min_notional_usd"],
                                        cfg["sim"]["price_tick"])}, name="ondo")  # no book at all
    hedge = sim(cfg, HEDGE, "sim_hedge", "lighter")
    checks = run(live_gate.ondo_sandbox(ondo, hedge, Ledger(":memory:"), cfg))
    seen = by_name(checks)
    assert seen["startup"].status == PASS
    assert seen["close-target IOC"].status == FAIL and "no mid" in seen["close-target IOC"].detail


def test_lighter_round_trip_books_the_fill_and_flattens(cfg):
    venue = sim(cfg, HEDGE, "sim_hedge", "lighter")
    ledger = Ledger(":memory:")
    checks = run(live_gate.lighter_round_trip(venue, ledger, cfg))
    assert [check.status for check in checks] == [PASS] * len(checks), checks
    assert [e["kind"] for e in ledger.events("fill")] == ["fill", "fill"]
    assert ledger.inventory(HEDGE, venue.name) == 0
    assert ledger.events("cursor")


def test_lighter_round_trip_waits_for_trades_listed_after_the_order_ends(cfg):
    # live 2026-11-20: /trades listed the IOC fills a few seconds after the order ended
    venue = sim(cfg, HEDGE, "sim_hedge", "lighter")
    venue.taker_rest_delay = 3.0

    async def tick(dt):
        venue.now += dt

    ledger = Ledger(":memory:")
    checks = run(live_gate.lighter_round_trip(venue, ledger, cfg, sleep=tick))
    assert [check.status for check in checks] == [PASS] * len(checks), checks
    assert ledger.inventory(HEDGE, venue.name) == 0


def test_lighter_thin_top_is_reported_as_a_partial_fill(cfg):
    # the IOC can only take $5 while the gate asks for at least $10
    venue = sim(cfg, HEDGE, "sim_hedge", "lighter", top=5.0)
    checks = run(live_gate.lighter_round_trip(venue, Ledger(":memory:"), cfg))
    seen = by_name(checks)
    assert seen["open IOC"].status == PASS
    assert seen["fill booked"].status == FAIL
    report = GateReport(live_gate.GATE_LIGHTER, True, ":memory:", tuple(checks))
    assert not report.ok and "FAIL" in live_gate.render(report)


# ------------------------------------------------------- venue-only behaviours

def test_post_only_crossing_at_the_ask_passes_and_a_fill_fails(cfg):
    ok = run(live_gate._post_only_check(FakeVenue(REJECTED_POST_ONLY), MARKET, cfg, True, "t"))
    assert ok.status == PASS
    bad = FakeVenue(ACCEPTED)
    rejected = run(live_gate._post_only_check(bad, MARKET, cfg, True, "t"))
    assert rejected.status == FAIL and bad.cancelled  # never leave it resting
    one_sided = run(live_gate._post_only_check(FakeVenue(two_sided=False), MARKET, cfg, True, "t"))
    assert one_sided.status == FAIL and "no two-sided book" in one_sided.detail


def test_dead_man_passes_only_when_the_venue_cancelled_the_quote(cfg):
    stop = asyncio.Event()

    async def check(venue):
        return await live_gate._dead_man_check(venue, MARKET, cfg, stop, venue.start_tasks(stop),
                                               noop, 0.0, "t")

    assert run(check(FakeVenue(state=CANCELED))).status == PASS
    gone = run(check(FakeVenue(state=None)))
    assert gone.status == PASS and "not found" in gone.detail
    still = FakeVenue(state=OPEN)
    failed = run(check(still))
    assert failed.status == FAIL and still.cancelled
    filled = FakeVenue(state=FILLED)
    also_failed = run(check(filled))
    assert also_failed.status == FAIL and "filled" in also_failed.detail
    assert [r.reduce_only for r in filled.placed] == [False, True]  # the flatten attempt


def test_gate_orders_clear_both_venue_minimums():
    meta = MarketMeta(0.0001, 10.0, 0.01, min_qty=0.0035)
    qty = live_gate._gate_qty(meta, 800.0)  # the close leg prints lower than mid
    assert qty * 800.0 >= 10.0 and qty >= 0.0035
    assert qty == pytest.approx(round(qty, 4))


# ------------------------------------------------------------------------- CLI

def test_dry_run_cli_writes_the_ledger_log_and_json(tmp_path, capsys):
    out, ledger_path = tmp_path / "gate.json", tmp_path / "gate.db"
    code = live_gate.main(["--gate", live_gate.GATE_ONDO, "--dry-run",
                           "--ledger", str(ledger_path), "--json", str(out)])
    text = capsys.readouterr().out
    assert code == 0
    assert "live gate ondo-sandbox (dry run)" in text and "-> PASS" in text
    assert ledger_path.exists()
    data = json.loads(out.read_text())
    assert data["ok"] is True
    assert {check["status"] for check in data["checks"]} == {PASS, SKIP}


def test_a_failing_gate_exits_non_zero(tmp_path, capsys, monkeypatch):
    async def failing(gate, cfg, ledger, price):
        return [live_gate.Check("startup", FAIL, "sabotaged"), live_gate.Check("book", SKIP, "")]

    monkeypatch.setattr(live_gate, "_dry_run", failing)
    code = live_gate.main(["--gate", live_gate.GATE_ONDO, "--dry-run",
                           "--ledger", str(tmp_path / "gate.db")])
    text = capsys.readouterr().out
    assert code == 1 and "-> FAIL" in text and "sabotaged" in text


def test_the_dry_run_needs_a_positive_price(tmp_path):
    with pytest.raises(SystemExit, match="price"):
        live_gate.main(["--gate", live_gate.GATE_ONDO, "--dry-run", "--price", "0"])


def test_a_gate_ledger_must_start_empty(tmp_path):
    path = tmp_path / "gate.db"
    assert live_gate.main(["--gate", live_gate.GATE_ONDO, "--dry-run",
                           "--ledger", str(path)]) == 0
    with pytest.raises(SystemExit, match="fresh"):
        live_gate.main(["--gate", live_gate.GATE_ONDO, "--dry-run", "--ledger", str(path)])


@pytest.mark.parametrize("gate", [live_gate.GATE_LIGHTER, live_gate.GATE_ONDO_LIVE])
def test_real_money_gates_require_an_explicit_live_confirmation(tmp_path, gate):
    with pytest.raises(SystemExit, match="confirm-live"):
        live_gate.main(["--gate", gate, "--ledger", str(tmp_path / "g.db")])


def test_the_production_ondo_gate_never_runs_the_dead_man_check(tmp_path, capsys):
    assert live_gate.main(["--gate", live_gate.GATE_ONDO_LIVE, "--dry-run",
                           "--ledger", str(tmp_path / "g.db")]) == 0
    assert "production: left to the sandbox gate" in capsys.readouterr().out


def test_the_sandbox_gate_refuses_production_urls_on_both_streams():
    live_gate.require_sandbox(OndoCredentials("k", "s", "https://api.ondoperps-sandbox.xyz",
                                              "wss://api.ondoperps-sandbox.xyz/ws"))
    with pytest.raises(SystemExit, match="refusing"):
        live_gate.require_sandbox(OndoCredentials("k", "s", "https://api.ondoperps.xyz",
                                                  "wss://api.ondoperps-sandbox.xyz/ws"))
    with pytest.raises(SystemExit, match="refusing"):  # a stale WS override is a real risk
        live_gate.require_sandbox(OndoCredentials("k", "s", "https://api.ondoperps-sandbox.xyz",
                                                  "wss://api.ondoperps.xyz/ws"))
