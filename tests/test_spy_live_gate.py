"""SPY gate tests (ticket 10): RH min-size + funding crossing (U5/U7), Arcus gate (U1/5% fee/dead-man), CLI."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.maker import live_gate  # noqa: E402
from entropy_arb.maker.config import load_spy_config  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.live_gate import FAIL, PASS, SKIP, GateReport  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import (ACCEPTED, CANCELED, FILLED, OPEN, REJECTED_POST_ONLY,  # noqa: E402
                                     MarketMeta, OrderStatus)
from tests.fixtures import clone_recorded, load_spy_fixtures  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LIVE_CFG = ROOT / "live" / "config-spy.yaml"
MARKET = "SPY-USD"
HEDGE = "SPY"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def spy_cfg():
    loaded, _ = load_spy_config(str(LIVE_CFG))
    return loaded


async def noop(_sec: float) -> None:
    return None


def by_name(checks):
    return {c.name: c for c in checks}


def spy_sim(cfg, market: str, meta_key: str, name: str, price: float = 720.0, top: float = 1e6,
            now: float = 1_795_719_580.0) -> SimVenue:
    meta = cfg[meta_key]
    v = SimVenue({market: MarketMeta(meta["qty_step"], meta["min_notional_usd"],
                                     meta["price_tick"], meta.get("min_qty", 0.0))}, name=name)
    v.now = now
    v.set_top(market, bid=price - 0.05, ask=price + 0.05, notional=top, ts=now)
    return v


# ------------------------------------------------------------------ Seam 1: rh_round_trip

def test_rh_round_trip_simulator_skips_funding_and_flattens(spy_cfg):
    rh = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0)
    ledger = Ledger(":memory:")
    checks = run(live_gate.rh_round_trip(rh, ledger, spy_cfg, cross_funding=False, sleep=noop))
    seen = by_name(checks)
    assert seen["open IOC & chain_id"].status == PASS
    assert seen["fill booked"].status == PASS
    assert seen["funding & u5/u7"].status == SKIP
    assert seen["close IOC"].status == PASS
    assert seen["residual in tolerance"].status == PASS
    assert seen["ledger matches venue"].status == PASS
    assert ledger.inventory(HEDGE, rh.name) == 0.0


def test_rh_round_trip_verifies_hourly_funding_and_uses_fresh_close_price(spy_cfg):
    # Starts 20s before UTC top-of-hour 1795719600 (= 2026-11-26T19:00:00Z).
    t0 = 1_795_719_580.0
    hour_ts = 1_795_719_600
    rh = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0, now=t0)
    t_clock = [t0]
    probe_calls: List[str] = []

    async def fake_sleep(dt: float) -> None:
        t_clock[0] += dt
        rh.now = t_clock[0]
        # Market drops by -$5 across the funding boundary; a stale close_px (~719.28)
        # exceeds bid=714.95 and would NOT fill, proving the close leg re-reads fresh mid!
        if t_clock[0] >= hour_ts:
            rh.set_top(HEDGE, bid=714.95, ask=715.05, notional=1e6, ts=t_clock[0])

    async def probe(phase: str, qty: float, open_px: float) -> Dict[str, Any]:
        probe_calls.append(phase)
        if phase == "pre":
            return {
                "collateral": 9.981,
                "usdg_margin_balance": 9.981,
                "usdg_asset_id": 3,
                "assets": [{"symbol": "USDG", "asset_id": 3, "decimals": 6, "margin_balance": "9.981000"}],
                "latest_funding_ts": hour_ts - 3600,
                "chain_id": 466324,
            }
        if phase == "funding":
            # Signed change returned in Lighter convention: negative = paid by long, or explicit paid field
            return {
                "collateral": 9.9806,
                "usdg_margin_balance": 9.9806,
                "position_funding": {
                    "market_id": 26,
                    "timestamp": hour_ts,
                    "position_size": f"{qty:.4f}",
                    "rate": "0.000004",
                    "change": "-0.0004",
                },
                "funding_rates_lighter_rate": 3.2e-5,
                "fundings_1h": {"timestamp": hour_ts, "rate": "0.0004", "direction": "long"},
                "assets": [{"symbol": "USDG", "asset_id": 3, "decimals": 6, "margin_balance": "9.980600"}],
            }
        return {
            "collateral": 9.9806 + qty * (714.95 - 720.05),
            "usdg_margin_balance": 9.9806 + qty * (714.95 - 720.05),
            "assets": [{"symbol": "USDG", "asset_id": 3, "decimals": 6}],
        }

    ledger = Ledger(":memory:")
    checks = run(live_gate.rh_round_trip(
        rh, ledger, spy_cfg,
        cross_funding=True, max_funding_wait_sec=120.0,
        funding_probe=probe, sleep=fake_sleep, clock=lambda: t_clock[0],
    ))
    seen = by_name(checks)
    assert [c.status for c in checks] == [PASS] * len(checks), checks
    assert probe_calls[:3] == ["pre", "funding", "post"]
    assert "466324" in seen["open IOC & chain_id"].detail
    assert "USDG" in seen["funding & u5/u7"].detail and "8.00x" in seen["funding & u5/u7"].detail
    fundings = ledger.events("funding")
    assert len(fundings) == 1 and fundings[0]["amount"] == pytest.approx(0.0004)
    assert ledger.inventory(HEDGE, rh.name) == 0.0


def test_rh_round_trip_aborts_and_flattens_when_hour_exceeds_max_wait(spy_cfg):
    t0 = 1_795_716_100.0  # 3500s away from next UTC hour
    rh = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0, now=t0)

    async def probe(phase: str, qty: float, open_px: float) -> Dict[str, Any]:
        return {"collateral": 9.981, "usdg_asset_id": 3, "assets": [{"symbol": "USDG", "asset_id": 3}],
                "chain_id": 466324}

    ledger = Ledger(":memory:")
    checks = run(live_gate.rh_round_trip(
        rh, ledger, spy_cfg,
        cross_funding=True, max_funding_wait_sec=600.0,
        funding_probe=probe, sleep=noop, clock=lambda: t0,
    ))
    seen = by_name(checks)
    assert seen["funding & u5/u7"].status == FAIL
    assert "max_funding_wait" in seen["funding & u5/u7"].detail
    assert run(rh.position(HEDGE)) == 0.0  # never left open!


def test_rh_round_trip_fails_on_venue_ledger_mismatch(spy_cfg):
    rh = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0)
    # Inject a stray unbooked venue position deviation >= reconcile_tol_hedge (0.01)
    rh.inject_position(HEDGE, 0.02)
    ledger = Ledger(":memory:")
    checks = run(live_gate.rh_round_trip(rh, ledger, spy_cfg, cross_funding=False, sleep=noop))
    seen = by_name(checks)
    assert seen["ledger matches venue"].status == FAIL


# ------------------------------------------------------------------ Seam 2: arcus_gate

def test_arcus_dry_run_verifies_remaining_qty_reprice_and_batch_exit(spy_cfg):
    t0 = 1_795_719_500.0
    arcus = spy_sim(spy_cfg, MARKET, "sim", "arcus:testnet:0x1:0", price=720.0, now=t0)
    hedge = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0, now=t0)
    ledger = Ledger(":memory:")
    checks = run(live_gate.arcus_gate(arcus, hedge, ledger, spy_cfg, sleep=noop, clock=lambda: arcus.now))
    seen = by_name(checks)
    assert seen["startup"].status == PASS
    assert seen["post-only reject"].status == SKIP
    assert seen["reprice & batch exit"].status == PASS
    assert seen["u1 & fee schedule"].status == SKIP
    assert seen["dead-man switch"].status == SKIP

    # Prove chain re-placed strictly on remaining open-chain qty (half of initial target_qty)
    place_intents = [
        e for e in ledger.events("intent")
        if e.get("action") == "place" and e.get("side") == "buy" and not e.get("reduce_only")
    ]
    assert len(place_intents) >= 2
    assert place_intents[1]["qty"] == pytest.approx(place_intents[0]["qty"] / 2, abs=1e-6)
    assert ledger.inventory(MARKET, arcus.name) == 0.0
    assert run(arcus.position(MARKET)) == 0.0


def test_arcus_startup_refuses_ledger_mismatch(spy_cfg):
    from entropy_arb.maker.venue import Fill

    arcus = spy_sim(spy_cfg, MARKET, "sim", "arcus:testnet:0x1:0", price=720.0)
    hedge = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0)
    ledger = Ledger(":memory:")
    ledger.book_fill(arcus.name, Fill("f1", "c1", MARKET, "buy", 720.0, 0.01, arcus.now))
    checks = run(live_gate.arcus_gate(arcus, hedge, ledger, spy_cfg, sleep=noop, clock=lambda: arcus.now))
    assert [c.name for c in checks] == ["startup"]
    assert checks[0].status == FAIL


def test_arcus_unbypassed_min_rest_blocks_early_reprice(spy_cfg):
    from entropy_arb.maker.lifecycle import Lifecycle
    from entropy_arb.maker.strategy import Desired, Quote

    t_now = [1_795_719_500.0]
    arcus = spy_sim(spy_cfg, MARKET, "sim", "arcus:testnet:0x1:0", price=720.0, now=t_now[0])
    ledger = Ledger(":memory:")
    lc = Lifecycle(arcus, ledger, MARKET, "spy-live", lambda: t_now[0], spy_cfg["lifecycle"], order_chain=True)
    run(lc.apply(Desired(bid=Quote(715.0, 0.016, open_qty=0.016))))
    first_coid = lc.live["buy"].coid
    t_now[0] += 10.0  # well below configured t_min_rest_sec=60s
    run(lc.apply(Desired(bid=Quote(714.0, 0.016, open_qty=0.016))))
    assert lc.live["buy"].coid == first_coid  # debounced by real 60s rule
    t_now[0] += 55.0  # past 60s
    run(lc.apply(Desired(bid=Quote(714.0, 0.016, open_qty=0.016))))
    assert lc.live["buy"].coid != first_coid


def test_arcus_u1_and_fee_probe_detects_multiplier_mismatch_and_fee_discount(spy_cfg):
    t0 = 1_795_719_500.0
    arcus = spy_sim(spy_cfg, MARKET, "sim", "arcus:testnet:0x1:0", price=720.0, now=t0)
    hedge = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0, now=t0)

    async def good_probe(open_coid: str, qty: float) -> Dict[str, Any]:
        del open_coid
        return {
            "size": qty,
            "averageEntryPrice": 720.0,
            "markPx": 721.0,
            "positionValueNotional": qty * 721.0,
            "unrealizedPnl": qty * (721.0 - 720.0),
            "taker_fee": qty * 720.0 * 2.1375 / 1e4,
            "taker_notional": qty * 720.0,
            "fee_tier_level": 0,
            "fee_discount_ppm": 50000,
        }

    ok_checks = run(live_gate.arcus_gate(
        arcus, hedge, Ledger(":memory:"), spy_cfg,
        u1_fee_probe=good_probe, sleep=noop, clock=lambda: arcus.now, dead_man=False,
    ))
    ok_seen = by_name(ok_checks)
    assert ok_seen["u1 & fee schedule"].status == PASS
    assert "2.1375 bps" in ok_seen["u1 & fee schedule"].detail and "5% discount APPLIED" in ok_seen["u1 & fee schedule"].detail

    arcus_bad = spy_sim(spy_cfg, MARKET, "sim", "arcus:testnet:0x1:0", price=720.0, now=t0)
    hedge_bad = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0, now=t0)

    async def bad_probe(open_coid: str, qty: float) -> Dict[str, Any]:
        del open_coid
        return {
            "size": qty,
            "averageEntryPrice": 720.0,
            "markPx": 721.0,
            "positionValueNotional": 10.0 * qty * 721.0,  # multiplier != 1
            "unrealizedPnl": 10.0 * qty * 1.0,
            "taker_fee": qty * 720.0 * 2.25 / 1e4,
            "taker_notional": qty * 720.0,
        }

    bad_checks = run(live_gate.arcus_gate(
        arcus_bad, hedge_bad, Ledger(":memory:"), spy_cfg,
        u1_fee_probe=bad_probe, sleep=noop, clock=lambda: arcus_bad.now, dead_man=False,
    ))
    assert by_name(bad_checks)["u1 & fee schedule"].status == FAIL


class FakeArcusDeadManVenue:
    kind, name = "arcus", "arcus:testnet:0x1:0"

    def __init__(self, state: str | None = CANCELED) -> None:
        self.state = state
        self.now = 1_795_719_500.0
        self._book = OrderBook()
        self._book.bids = {719.95: 1e4}
        self._book.asks = {720.05: 1e4}
        self._book.ready = True
        self._book.last_update_ts = self._book.alive_ts = self.now
        self.placed: List[Any] = []
        self.cancelled: List[str] = []
        self.deadman_calls: List[bool] = []
        self._pos = 0.0

    def meta(self, market: str) -> MarketMeta:
        del market
        return MarketMeta(0.001, 5.0, 0.01, min_qty=0.001)

    def book(self, market: str) -> OrderBook:
        del market
        return self._book

    def disconnected_at(self):
        return None

    async def refresh_dead_man(self, *, disarm: bool = False) -> None:
        self.deadman_calls.append(disarm)

    def start_tasks(self, stop: asyncio.Event, notify=None):
        del notify

        async def _hb() -> None:
            try:
                while not stop.is_set():
                    await self.refresh_dead_man(disarm=False)
                    await asyncio.sleep(60.0)
            except asyncio.CancelledError:
                raise
            await self.refresh_dead_man(disarm=True)

        return [asyncio.create_task(_hb())]

    async def place(self, req) -> str:
        self.placed.append(req)
        return ACCEPTED

    async def cancel(self, coid: str) -> bool:
        self.cancelled.append(coid)
        return True

    async def query_order(self, coid: str):
        return None if self.state is None else OrderStatus(coid, self.state, 0.0)


def test_arcus_dead_man_does_not_disarm_timer_and_requires_cancel(spy_cfg):
    async def check(venue: FakeArcusDeadManVenue):
        stop = asyncio.Event()
        tasks = venue.start_tasks(stop)
        await asyncio.sleep(0)  # let heartbeat arm once
        return await live_gate._arcus_dead_man_check(
            venue, MARKET, spy_cfg, stop, tasks, noop, 0.0, "g1",
        )

    v_ok = FakeArcusDeadManVenue(state=CANCELED)
    res_ok = run(check(v_ok))
    assert res_ok.status == PASS
    # Must arm first, wait while task cancelled (no premature disarm!), and disarm only AFTER checking!
    assert v_ok.deadman_calls[0] is False
    assert v_ok.deadman_calls[-1] is True
    assert v_ok.deadman_calls.count(True) == 1

    v_open = FakeArcusDeadManVenue(state=OPEN)
    res_open = run(check(v_open))
    assert res_open.status == FAIL and v_open.cancelled
    assert v_open.deadman_calls[-1] is True

    v_fill = FakeArcusDeadManVenue(state=FILLED)
    res_fill = run(check(v_fill))
    assert res_fill.status == FAIL and [r.reduce_only for r in v_fill.placed] == [False, True]


# ------------------------------------------------------------------ Seam 3: testnet URL guard & CLI

def test_arcus_sandbox_refuses_mainnet_urls():
    from entropy_arb.maker.venue_arcus import ArcusCredentials, MAINNET_BASE, MAINNET_WS, TESTNET_BASE, TESTNET_WS

    live_gate.require_arcus_testnet(ArcusCredentials("0x" + "11" * 20, 0, "11" * 32, "22" * 32,
                                                     TESTNET_BASE, TESTNET_WS))
    with pytest.raises(SystemExit, match="testnet"):
        live_gate.require_arcus_testnet(ArcusCredentials("0x" + "11" * 20, 0, "11" * 32, "22" * 32,
                                                         MAINNET_BASE, TESTNET_WS))
    with pytest.raises(SystemExit, match="testnet"):
        live_gate.require_arcus_testnet(ArcusCredentials("0x" + "11" * 20, 0, "11" * 32, "22" * 32,
                                                         TESTNET_BASE, MAINNET_WS))


@pytest.mark.parametrize("gate", [live_gate.GATE_ARCUS_LIVE, live_gate.GATE_RH_LIVE])
def test_spy_live_gates_require_confirm_live(tmp_path, monkeypatch, gate):
    async def forbid_live(*_args, **_kwargs):
        raise AssertionError("_live must never execute without --confirm-live")

    monkeypatch.setattr(live_gate, "_live", forbid_live)
    with pytest.raises(SystemExit, match="confirm-live"):
        live_gate.main(["--gate", gate, "--config", str(LIVE_CFG),
                        "--ledger", str(tmp_path / "spy.db")])


@pytest.mark.parametrize("gate", [live_gate.GATE_ARCUS_SANDBOX, live_gate.GATE_ARCUS_LIVE, live_gate.GATE_RH_LIVE])
def test_spy_dry_run_cli_routes_with_spy_config(tmp_path, capsys, monkeypatch, gate):
    # Prevent dry-run wall-clock sleep(1.5) inside rh_round_trip when invoking via CLI.
    orig_rh = live_gate.rh_round_trip

    async def fast_rh(*args, **kwargs):
        kwargs.setdefault("cross_funding", False)
        kwargs.setdefault("sleep", noop)
        return await orig_rh(*args, **kwargs)

    if gate == live_gate.GATE_RH_LIVE:
        monkeypatch.setattr(live_gate, "rh_round_trip", fast_rh)

    out, ledger_path = tmp_path / f"{gate}.json", tmp_path / f"{gate}.db"
    code = live_gate.main([
        "--gate", gate, "--dry-run", "--price", "720",
        "--ledger", str(ledger_path), "--json", str(out),
    ])
    text = capsys.readouterr().out
    assert code == 0 and "-> PASS" in text
    data = json.loads(out.read_text())
    assert data["gate"] == gate and data["ok"] is True


def _make_recorded_arcus_venue(positions_payload: Dict[str, Any], fx: Dict[str, Any], *, info: Dict[str, Any]):
    class _RecordedArcusRest:
        class creds:
            address = "0x1234567890abcdef1234567890abcdef12345678"

        async def get_positions(self):
            return positions_payload

        async def get_fills(self, market: str, limit: int = 15):
            del market, limit
            return fx["arcus_fills"]

        async def _request(self, method: str, path: str, *, allow_404: bool = False):
            del method, path, allow_404
            return 200, fx["arcus_account_stats"]

    class _RecordedArcusVenue:
        market = MARKET
        market_id = 23
        rest = _RecordedArcusRest()
        _coid_to_oid = {"spy-live-g719897-open": "b71d28c2856d47ef"}

    venue = _RecordedArcusVenue()
    venue.info = info  # type: ignore[attr-defined]
    return venue


def test_arcus_default_u1_fee_probe_parses_position_schema_and_catches_upnl_error():
    fx = load_spy_fixtures()
    pos_23 = clone_recorded(
        fx["arcus_positions_open"]["positions"]["23"],
        averageEntryPrice="720.95",
        markPx="720.90",
        positionValueNotional="5.7672",
        unrealizedPnl="-0.0004",
    )
    def _eval_pos(pos_payload: Dict[str, Any], *, info: Dict[str, Any]) -> Any:
        v = _make_recorded_arcus_venue({"positions": {"23": pos_payload}, "total": 1}, fx, info=info)
        res_data = run(live_gate._default_arcus_u1_fee_probe(v, noop)("spy-live-g719897-open", 0.008))
        return res_data, live_gate._evaluate_u1_and_fee(res_data)

    data, ok = _eval_pos(pos_23, info={"markPrice": "720.88"})
    assert ok.status == PASS
    assert "2.1300 bps" in ok.detail and "5% discount APPLIED" in ok.detail
    assert "uPnL=-0.000400" in ok.detail

    # Tiny uPnL deviation (> 1e-4) must be caught as FAIL.
    bad = live_gate._evaluate_u1_and_fee({**data, "unrealizedPnl": -0.002})
    assert bad.status == FAIL and "uPnL=" in bad.detail

    # Missing markPx alone MUST FAIL rather than falling back to markPrice or venue.info["markPrice"].
    no_mark_pos = {k: v for k, v in pos_23.items() if k != "markPx"}
    no_mark_pos["markPrice"] = "720.90"
    _, no_mark_res = _eval_pos(no_mark_pos, info={"markPrice": "720.90"})
    assert no_mark_res.status == FAIL and "incomplete position telemetry" in no_mark_res.detail

    # Missing averageEntryPrice alone MUST FAIL rather than falling back to avgEntryPrice.
    no_entry_pos = {k: v for k, v in pos_23.items() if k != "averageEntryPrice"}
    no_entry_pos["avgEntryPrice"] = "720.95"
    _, no_entry_res = _eval_pos(no_entry_pos, info={})
    assert no_entry_res.status == FAIL and "incomplete position telemetry" in no_entry_res.detail

    # Direct _evaluate_u1_and_fee rejects legacy avgEntryPrice / markPrice keys independently.
    legacy_direct = live_gate._evaluate_u1_and_fee({
        "size": 0.008, "avgEntryPrice": 720.95, "markPrice": 720.90,
        "positionValueNotional": 5.7672, "unrealizedPnl": -0.0004,
        "taker_notional": 5.76, "taker_fee": 0.0012,
    })
    assert legacy_direct.status == FAIL and "incomplete position telemetry" in legacy_direct.detail


def test_arcus_batch_exit_fails_when_hedge_residual_blocks_four_cond_completion(spy_cfg):
    from entropy_arb.maker.venue import Fill

    t0 = 1_795_719_500.0
    arcus = spy_sim(spy_cfg, MARKET, "sim", "arcus:testnet:0x1:0", price=720.0, now=t0)
    hedge = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0, now=t0)
    ledger = Ledger(":memory:")
    core = live_gate._arcus_spy_core(arcus, hedge, ledger, spy_cfg, lambda: arcus.now)
    run(core.start())
    # Open 0.008 on Arcus and 0.02 on hedge (0.02 >= hedge_min_qty=0.01 blocks 4-cond exit!)
    arcus.inject_fill(MARKET, "buy", 720.0, 0.008, coid="b-arcus")
    hedge.inject_fill(HEDGE, "buy", 720.0, 0.02, coid="b-hedge")
    run(core._pull_fills())
    run(core.hedger.sync_fills())
    # Unwind only Arcus to 0; hedge keeps 0.02? Keep hedge at -0.02 short via sell:
    hedge.inject_fill(HEDGE, "sell", 720.0, 0.04, coid="s-hedge")  # net hedge = -0.02
    run(core.hedger.sync_fills())
    res = run(live_gate._finish_batch_exit(core, arcus, ledger, MARKET, spy_cfg, 0.008, noop))
    # Core._unwind holds keep_hedged? Wait: tradable is True, so unwind flattens Arcus to 0, while
    # hedge still holds -0.02 -> 4-cond exit_view.waiting_exit_buy must stay True -> FAIL!
    assert res.status == FAIL and "4-cond exit incomplete" in res.detail


def test_rh_funding_rejects_non_usdg_and_unaligned_timestamp(spy_cfg):
    from entropy_arb.maker.venue_lighter import LighterHedgeVenue  # noqa: F401

    rh = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0)
    hour_ts = 1_795_719_600
    pre = {"collateral": 10.0, "usdg_asset_id": 3}

    bad_usdc = live_gate._evaluate_rh_funding(
        {
            "collateral": 10.0,
            "assets": [{"symbol": "USDC", "asset_id": 0, "margin_mode": "enabled"}],
            "position_funding": {"market_id": 26, "timestamp": hour_ts, "rate": "4e-6", "change": "-0.0001"},
        },
        pre, hour_ts, rh, Ledger(":memory:"), HEDGE,
    )
    assert bad_usdc.status == FAIL and "unexpected RH collateral" in bad_usdc.detail

    bad_ts = live_gate._evaluate_rh_funding(
        {
            "collateral": 10.0,
            "assets": [{"symbol": "USDG", "asset_id": 3, "margin_mode": "enabled"}],
            "position_funding": {"market_id": 26, "timestamp": hour_ts + 123, "rate": "4e-6", "change": "-0.0001"},
        },
        pre, hour_ts, rh, Ledger(":memory:"), HEDGE,
    )
    assert bad_ts.status == FAIL and "not aligned to UTC hour" in bad_ts.detail


def test_rh_round_trip_aborts_on_partial_fill_and_flattens(spy_cfg):
    rh = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0, top=11.0)
    # 0.02 qty needs ~$14.4, only $11 on top -> fills partial (~0.0152) < 0.02 -> must fail & flatten immediately!
    checks = run(live_gate.rh_round_trip(rh, Ledger(":memory:"), spy_cfg, cross_funding=True, sleep=noop))
    seen = by_name(checks)
    assert seen["fill booked"].status == FAIL
    assert "funding & u5/u7" not in seen  # never waited an hour after partial open fill
    assert run(rh.position(HEDGE)) == 0.0


def test_rh_funding_rejects_collateral_mismatch_and_non_hourly_interval(spy_cfg):
    rh = spy_sim(spy_cfg, HEDGE, "sim_hedge", "lighter-rh", price=720.0)
    hour_ts = 1_795_719_600
    pre = {"collateral": 10.0, "usdg_asset_id": 3, "latest_funding_ts": hour_ts - 1800}

    bad_interval = live_gate._evaluate_rh_funding(
        {"collateral": 9.9999, "assets": [{"symbol": "USDG", "asset_id": 3}],
         "position_funding": {"market_id": 26, "timestamp": hour_ts, "rate": "4e-6", "change": "-0.0001"}},
        pre, hour_ts, rh, Ledger(":memory:"), HEDGE,
    )
    assert bad_interval.status == FAIL and "interval" in bad_interval.detail

    bad_col = live_gate._evaluate_rh_funding(
        {"collateral": 9.0, "assets": [{"symbol": "USDG", "asset_id": 3}],
         "position_funding": {"market_id": 26, "timestamp": hour_ts, "rate": "4e-6", "change": "-0.0001"}},
        {"collateral": 10.0, "usdg_asset_id": 3, "latest_funding_ts": hour_ts - 3600},
        hour_ts, rh, Ledger(":memory:"), HEDGE,
    )
    assert bad_col.status == FAIL and "collateral delta" in bad_col.detail


def test_arcus_dead_man_preserves_ws_stream_while_cancelling_deadman_only(spy_cfg):
    ws_cancelled = [False]

    class _DualTaskVenue(FakeArcusDeadManVenue):
        def start_tasks(self, stop: asyncio.Event, notify=None):
            del notify
            dm = super().start_tasks(stop)[0]
            dm.set_name("arcus-deadman-test")

            async def _ws() -> None:
                try:
                    await stop.wait()
                except asyncio.CancelledError:
                    ws_cancelled[0] = True
                    raise

            ws_t = asyncio.create_task(_ws(), name="arcus-ws-test")
            return [ws_t, dm]

    async def run_check():
        v = _DualTaskVenue(state=CANCELED)
        stop = asyncio.Event()
        tasks = v.start_tasks(stop)
        await asyncio.sleep(0)
        res = await live_gate._arcus_dead_man_check(v, MARKET, spy_cfg, stop, tasks, noop, 0.0, "g2")
        ws_alive_during_wait = not ws_cancelled[0]
        await live_gate._cancel_tasks(stop, tasks)
        return res, ws_alive_during_wait

    res, ws_alive = run(run_check())
    assert res.status == PASS and ws_alive is True


def test_u1_fee_probe_rejects_missing_taker_notional_and_rh_rejects_wrong_chain_id(spy_cfg):
    bad = live_gate._evaluate_u1_and_fee({
        "size": 0.008, "averageEntryPrice": 720.0, "markPx": 721.0,
        "positionValueNotional": 0.008 * 721.0, "unrealizedPnl": 0.008,
        "taker_notional": 0.0, "taker_fee": 0.0,
    })
    assert bad.status == FAIL and "missing taker fill fee" in bad.detail

    class _WrongChainSim(SimVenue):
        class _Base:
            class _Prof:
                chain_id = 300
            profile = _Prof()
        base = _Base()

        def start_tasks(self, stop: asyncio.Event, notify=None):
            del notify
            return [asyncio.create_task(stop.wait())]

    meta = spy_cfg["sim_hedge"]
    rh = _WrongChainSim({HEDGE: MarketMeta(meta["qty_step"], meta["min_notional_usd"],
                                           meta["price_tick"], meta.get("min_qty", 0.0))}, name="lighter-rh")
    rh.set_top(HEDGE, bid=719.95, ask=720.05, notional=1e6, ts=1_795_719_580.0)
    checks = run(live_gate.rh_round_trip(rh, Ledger(":memory:"), spy_cfg, cross_funding=False, sleep=noop))
    seen = by_name(checks)
    assert seen["open IOC & chain_id"].status == FAIL and "chain_id=300" in seen["open IOC & chain_id"].detail


def test_recorded_mainnet_fixtures_validate_u1_fee_and_rh_u5_u7():
    fixtures = load_spy_fixtures()
    venue = _make_recorded_arcus_venue(fixtures["arcus_positions_open"], fixtures, info={})
    arcus_data = run(live_gate._default_arcus_u1_fee_probe(venue, noop)("spy-live-g719897-open", 0.008))
    u1_check = live_gate._evaluate_u1_and_fee(arcus_data)
    assert u1_check.status == PASS
    assert "notional=5.7672==size*mark" in u1_check.detail
    assert "uPnL=+0.000560==size*(mark-entry)" in u1_check.detail
    assert "5% discount APPLIED" in u1_check.detail

    class _RecordedRhBase:
        market_id = 26

        class profile:
            chain_id = 466324

        def __init__(self) -> None:
            self._acct_calls = 0

        async def _account(self):
            self._acct_calls += 1
            key = "lighter_rh_pre_account" if self._acct_calls == 1 else "lighter_rh_post_funding_account"
            return fixtures[key]["accounts"][0]

        async def _get(self, path: str, params=None):
            del params
            if path == "/api/v1/funding-rates":
                return fixtures["lighter_rh_funding_rates"]
            if path == "/api/v1/fundings":
                return fixtures["lighter_rh_fundings_1h"]
            raise AssertionError(f"unexpected RH path {path}")

    class _RecordedRhVenue:
        name = "lighter-rh"
        _account_index = 47768
        base = _RecordedRhBase()

        async def _get_auth(self, path: str, params):
            del params
            if path == "/api/v1/positionFunding":
                return fixtures["lighter_rh_position_funding"]
            raise AssertionError(f"unexpected auth path {path}")

    rh_venue: Any = _RecordedRhVenue()
    probe = live_gate._default_rh_funding_probe(rh_venue, 1_795_719_600, noop)
    pre_snap = run(probe("pre", 0.0146, 720.82))
    funding_snap = run(probe("funding", 0.0146, 720.82))
    rh_check = live_gate._evaluate_rh_funding(funding_snap, pre_snap, 1_795_719_600, rh_venue, Ledger(":memory:"), HEDGE)
    assert rh_check.status == PASS
    assert "asset=USDG(id=3)" in rh_check.detail
    assert "28.00x" in rh_check.detail and "1h_hist=0.0004/long" in rh_check.detail
