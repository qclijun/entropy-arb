"""Corporate-action gate (ticket 13): event calendar, no-open windows, cross-event handling."""
import asyncio
import datetime as dt
import os
import sys
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.core import Core  # noqa: E402
from entropy_arb.maker.corporate import (CorporateWatch, dividend_window, parse_actions,  # noqa: E402
                                         prev_trading_day)
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.risk import L3  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.strategy_spy import decide  # noqa: E402
from entropy_arb.maker.venue import MarketMeta  # noqa: E402
from entropy_arb.maker.window import BoostSession, BoostWindow  # noqa: E402

ET = ZoneInfo("America/New_York")
UTC = dt.timezone.utc
HOLIDAYS = frozenset({"2026-11-26", "2026-12-25", "2027-01-18"})
SPY_META = MarketMeta(qty_step=0.001, min_notional=5.0, price_tick=0.01, min_qty=0.001)
RH_META = MarketMeta(qty_step=0.01, min_notional=10.0, price_tick=0.01, min_qty=0.01)


def et(*a):
    return dt.datetime(*a, tzinfo=ET).timestamp()


def action(id_="CA-DIV", type_="CASH_DIVIDEND", status="CONFIRMED", version=1, ex="2026-12-21",
           **extra):
    eff = dt.datetime.fromisoformat(ex).replace(tzinfo=ET) - dt.timedelta(hours=3, minutes=55)
    return {"id": id_, "sourceId": "src", "marketId": 23, "marketDisplayName": "SPY-USD",
            "type": type_, "status": status, "version": version,
            "updatedAt": "2026-11-20T00:00:00Z", "statusUpdatedAt": "2026-11-20T00:00:00Z",
            "exDate": ex, "effectiveTime": eff.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            **extra}


def payload(*acts):
    return {"marketId": 23, "marketDisplayName": "SPY-USD", "corporateActions": list(acts)}


class Feed:
    """Mutable read-only sources standing in for Arcus corporateActions and RH market status."""

    def __init__(self, *acts):
        self.body = payload(*acts)
        self.status = "active"
        self.fail = False

    async def actions(self):
        if self.fail:
            raise RuntimeError("down")
        return self.body

    async def rh_status(self):
        return self.status


def watch(feed, **kw):
    args = dict(market="SPY-USD", holidays=HOLIDAYS, reviewed_ids=frozenset(), refresh_sec=60.0,
                max_age_sec=300.0)
    args.update(kw)
    return CorporateWatch(feed.actions, feed.rh_status, **args)


# ------------------------------------------------------------------ pure calendar


def test_parse_actions_reads_arcus_schema_and_rejects_malformed():
    acts = parse_actions(payload(action(), action("CA-S", "SPLIT", "APPLIED", 3, "2026-12-01",
                                              ratioNumerator=4, ratioDenominator=1,
                                              splitTime="2026-12-01T01:05:03Z")), "SPY-USD")
    div, split = acts
    assert (div.id, div.type, div.version, div.ex_date) == ("CA-DIV", "CASH_DIVIDEND", 1, dt.date(2026, 12, 21))
    assert div.ratio is None and div.split_ts is None
    assert split.ratio == 4.0 and split.split_ts == dt.datetime(2026, 12, 1, 1, 5, 3, tzinfo=UTC).timestamp()
    for bad in ({"corporateActions": "x"}, payload({**action(), "exDate": "21/12/2026"}),
                payload({**action(), "version": "one"}), payload({k: v for k, v in action().items() if k != "type"}),
                payload({**action(), "marketDisplayName": "QQQ-USD"}), {}):
        with pytest.raises(ValueError):
            parse_actions(bad, "SPY-USD")


@pytest.mark.parametrize("ex, prev", [
    ("2026-12-21", "2026-12-18"),   # Monday -> previous Friday
    ("2026-11-27", "2026-11-25"),   # day after Thanksgiving -> Wednesday
    ("2027-01-19", "2027-01-15"),   # Tuesday after MLK Monday -> Friday
    ("2026-12-16", "2026-12-15"),   # plain weekday
])
def test_prev_trading_day_skips_weekends_and_holidays(ex, prev):
    assert prev_trading_day(dt.date.fromisoformat(ex), HOLIDAYS) == dt.date.fromisoformat(prev)


def test_dividend_window_follows_et_across_dst():
    # winter: Fri 09:30 EST .. Mon 10:00 EST
    assert dividend_window(dt.date(2026, 12, 21), HOLIDAYS) == (
        dt.datetime(2026, 12, 18, 14, 30, tzinfo=UTC).timestamp(),
        dt.datetime(2026, 12, 21, 15, 0, tzinfo=UTC).timestamp())
    # DST starts Sun 2027-03-14: Fri 09:30 EST (14:30Z) .. Mon 10:00 EDT (14:00Z)
    assert dividend_window(dt.date(2027, 3, 15), HOLIDAYS) == (
        dt.datetime(2027, 3, 12, 14, 30, tzinfo=UTC).timestamp(),
        dt.datetime(2027, 3, 15, 14, 0, tzinfo=UTC).timestamp())


# ------------------------------------------------------------------ watch


def test_missing_stale_or_invalid_calendar_blocks_opening():
    feed = Feed()
    w = watch(feed)
    t = et(2026, 12, 1, 12, 0)
    assert w.opening_block(t) == "calendar_missing"
    feed.fail = True
    asyncio.run(w.refresh(t))
    assert w.opening_block(t) == "calendar_missing"
    feed.fail = False
    asyncio.run(w.refresh(t + 30))
    assert w.opening_block(t + 30) == "calendar_missing"  # retry waits refresh_sec
    asyncio.run(w.refresh(t + 60))
    assert w.opening_block(t + 60) is None
    feed.fail = True
    asyncio.run(w.refresh(t + 359))
    assert w.opening_block(t + 359) is None
    assert w.opening_block(t + 361) == "calendar_stale"
    feed.fail, feed.body = False, {"corporateActions": [{"id": 1}]}
    asyncio.run(w.refresh(t + 420))
    assert w.opening_block(t + 420) == "calendar_invalid"


def test_dividend_and_value_event_windows_block_opening_and_force_exit():
    feed = Feed(action(), action("CA-X", status="CANCELLED", ex="2026-12-16"))
    w = watch(feed, max_age_sec=float("inf"))
    asyncio.run(w.refresh(et(2026, 12, 15, 12, 0)))
    assert w.opening_block(et(2026, 12, 15, 12, 0)) is None  # cancelled action has no window
    assert w.opening_block(et(2026, 12, 18, 9, 29)) is None
    assert w.opening_block(et(2026, 12, 18, 9, 30)).startswith("dividend_window:CA-DIV")
    assert w.exit_window(et(2026, 12, 20, 12, 0))
    assert w.opening_block(et(2026, 12, 21, 10, 0)) is None and not w.exit_window(et(2026, 12, 21, 10, 0))

    feed.body = payload(action("CA-S", "SPLIT", "ANNOUNCED", ex="2027-06-01", ratioNumerator=2,
                               ratioDenominator=1))
    t = et(2026, 12, 22, 12, 0)
    asyncio.run(w.refresh(t))
    assert w.opening_block(t) == "value_event:CA-S" and w.exit_window(t)
    reviewed = watch(feed, reviewed_ids=frozenset({"CA-S"}), max_age_sec=float("inf"))
    asyncio.run(reviewed.refresh(t))
    assert reviewed.opening_block(t) is None and not reviewed.exit_window(t)


def test_cross_event_on_rh_status_or_version_change_while_holding():
    feed = Feed(action())
    w = watch(feed)
    t = et(2026, 12, 1, 12, 0)
    asyncio.run(w.refresh(t))
    assert w.cross_event(has_position=True) is None
    feed.body = payload(action(version=2))
    asyncio.run(w.refresh(t + 61))
    assert w.cross_event(has_position=True) == "arcus_version:CA-DIV:1->2"
    # flat: a version change only moves the baseline
    w2 = watch(feed)
    asyncio.run(w2.refresh(t))
    feed.body = payload(action(version=3))
    asyncio.run(w2.refresh(t + 61))
    assert w2.cross_event(has_position=False) is None
    assert w2.cross_event(has_position=True) is None
    feed.status = "inactive"
    asyncio.run(w2.refresh(t + 122))
    assert w2.cross_event(has_position=False) is None  # flat: block opening, do not latch
    assert w2.opening_block(t + 122) == "rh_status:inactive"
    assert w2.cross_event(has_position=True) == "rh_status:inactive"
    # a withdrawn action while holding is a cross-event too
    feed.status, feed.body = "active", payload()
    asyncio.run(w2.refresh(t + 183))
    assert w2.cross_event(has_position=True) == "arcus_removed:CA-DIV"


def test_unreadable_rh_status_blocks_opening():
    feed = Feed()

    async def broken():
        raise RuntimeError("orderBooks down")
    w = CorporateWatch(feed.actions, broken, market="SPY-USD", holidays=HOLIDAYS,
                       reviewed_ids=frozenset(), refresh_sec=60.0, max_age_sec=300.0)
    t = et(2026, 12, 1, 12, 0)
    asyncio.run(w.refresh(t))
    assert w.opening_block(t) == "rh_status_unknown"


def test_new_splits_reports_each_applied_split_once_after_watch_start():
    old = action("CA-OLD", "SPLIT", "APPLIED", 2, "2026-01-05", ratioNumerator=3, ratioDenominator=1,
                 splitTime="2026-01-05T01:05:03Z")
    feed = Feed(old)
    w = watch(feed, reviewed_ids=frozenset({"CA-OLD", "CA-S"}))
    t = et(2026, 12, 1, 19, 0)
    asyncio.run(w.refresh(t))
    assert w.new_splits(t) == []  # applied before we watched: history, not ours to rescale
    split = action("CA-S", "SPLIT", "APPLIED", 2, "2026-12-02", ratioNumerator=4, ratioDenominator=1,
                   splitTime="2026-12-02T01:05:03Z")
    feed.body = payload(old, split)
    asyncio.run(w.refresh(t + 3600))
    assert w.new_splits(t + 3600) == []  # 01:00Z: splitTime 01:05Z not reached yet
    got = w.new_splits(t + 2 * 3600)
    assert [(a.id, a.ratio) for a in got] == [("CA-S", 4.0)]
    assert w.new_splits(t + 3 * 3600) == []  # once only


# ------------------------------------------------------------------ core


def _cfg():
    return {
        "maker": {"instance": "spy1", "market": "SPY-USD", "ledger": ":memory:"},
        "quote": {"size_usd": 1000.0, "pos_cap_usd": 1000.0, "t_stale_book_sec": 90.0},
        "lifecycle": {"t_min_rest_sec": 1.0, "min_reprice_bps": 2.0, "n_reject": 3,
                      "t_backoff_sec": 60.0, "qty_tol": 0.0, "unknown_window_sec": 30.0},
        "core": {"reconcile_sec": 30.0, "reconcile_tol": 0.001, "reconcile_tol_hedge": 0.01,
                 "passive_multiplier": 1.0, "hedge_multiplier": 1.0},
        "risk": {"t_cool_sec": 60.0, "arcus_push_gap_sec": 10.0, "hedge_push_gap_sec": 5.0,
                 "n_err": 3, "unhedged_alarm_usd": 500.0, "t_hedge_timeout_sec": 10.0,
                 "vol_1m_bps": 2400.0, "vol_cool_sec": 300.0, "basis_dev_bps": 1000.0,
                 "basis_window_sec": 3600.0, "basis_cool_sec": 300.0, "margin_l2": 0.6,
                 "t_force_sec": 120.0, "daily_loss_limit_usd": 20.0, "campaign_loss_limit_usd": 150.0,
                 "max_opening_wear_usd": 5.0, "max_batch_hold_sec": 900.0},
        "loss": {"arcus_maker_fee_bps": 0.0, "arcus_exit_bps": 2.25, "hedge_exit_bps": 0.0},
        "hedge": {"market": "SPY", "slip_bps": 5.0, "push_confirm_sec": 5.0, "unwind_slip_bps": 15.0},
    }


class Rig:
    def __init__(self, feed, now):
        self.arcus = SimVenue({"SPY-USD": SPY_META}, name="arcus")
        self.rh = SimVenue({"SPY": RH_META}, name="lighter-rh")
        self.led = Ledger(":memory:")
        self.now = now
        win = BoostWindow((BoostSession("UTC", "00:00", "24:00", frozenset(range(7))),), verified=True)
        self.core = Core(self.arcus, self.rh, self.led, _cfg(), clock=lambda: self.now, decider=decide,
                         order_chain=True, boost_window=win, corporate=watch(feed))
        self.tick(0.0)
        asyncio.run(self.core.start())

    def tick(self, dt_sec, px=700.0):
        self.now += dt_sec
        self.arcus.now = self.rh.now = self.now
        self.arcus.set_top("SPY-USD", bid=px, ask=px + 0.1, notional=1e6, ts=self.now)
        self.rh.set_top("SPY", bid=px, ask=px + 0.1, notional=1e6, ts=self.now)

    def step(self, dt_sec=1.0, px=700.0):
        self.tick(dt_sec, px)
        asyncio.run(self.core.step())

    def go_long(self, qty=1.0):
        self.arcus.on_trade("SPY-USD", ts=self.now, px=700.0, notional=700.0 * qty, aggressor="sell")
        self.step()
        assert abs(self.led.inventory("SPY-USD", "arcus") - qty) < 1e-9
        assert abs(self.led.inventory("SPY", "lighter-rh") + qty) < 1e-9

    def books_match(self):
        return (abs(self.led.inventory("SPY-USD", "arcus") - self.arcus._pos["SPY-USD"]) < 1e-9
                and abs(self.led.inventory("SPY", "lighter-rh") - self.rh._pos["SPY"]) < 1e-9)


def test_core_no_opening_without_calendar_or_inside_dividend_window():
    t = et(2026, 12, 18, 9, 0)
    feed = Feed(action())
    rig = Rig(feed, t)
    feed.fail = True
    rig.core.corporate = watch(feed)  # never fetched -> missing
    rig.step()
    assert rig.arcus.open_orders("SPY-USD") == []
    assert rig.led.events("corporate_block")[-1]["reason"] == "calendar_missing"
    feed.fail = False
    rig.step(60)  # next refresh
    assert len(rig.arcus.open_orders("SPY-USD")) == 2
    rig.step(31 * 60)  # 09:31 ET Friday: inside the window
    assert rig.arcus.open_orders("SPY-USD") == []
    assert rig.led.events("corporate_block")[-1]["reason"].startswith("dividend_window:CA-DIV")


def test_core_window_start_reuses_hold_expiry_taker_unwind():
    feed = Feed(action())
    rig = Rig(feed, et(2026, 12, 18, 9, 28))
    rig.step()
    rig.go_long()
    rig.step(120)  # 09:30 ET: window opens with a batch still held
    assert rig.core.gate.hold_expired
    assert any("-unwind-" in e["coid"] for e in rig.led.events("intent"))
    assert abs(rig.led.inventory("SPY-USD", "arcus")) < 1e-9
    assert abs(rig.led.inventory("SPY", "lighter-rh")) < 1e-9
    assert rig.arcus.open_orders("SPY-USD") == [] and rig.books_match()


def test_core_rh_settlement_trips_l3_and_reduces_arcus_to_rh_leg():
    feed = Feed()
    rig = Rig(feed, et(2026, 12, 1, 12, 0))
    rig.step()
    rig.go_long()
    rh_intents = len([e for e in rig.led.events("intent") if e["venue"] == "lighter-rh"])
    # RH delists and settles at mark 701, 0 fee
    rig.rh.inject_fill("SPY", "buy", 701.0, 1.0, coid="market-settlement")
    feed.status = "market-settlement"
    rig.step(61)
    rig.step()
    rig.step()
    assert rig.core.gate.level == L3 and ("corporate_event", L3) in rig.core.gate.active()
    settle = [e for e in rig.led.events("fill") if e["venue"] == "lighter-rh" and e["coid"] == "market-settlement"]
    assert len(settle) == 1 and settle[0]["px"] == 701.0 and settle[0]["fee"] == 0.0
    assert len([e for e in rig.led.events("intent") if e["venue"] == "lighter-rh"]) == rh_intents
    assert abs(rig.led.inventory("SPY-USD", "arcus")) < 1e-9 and rig.books_match()


def test_core_arcus_split_rescales_ledger_without_pnl_and_keeps_hedged_leg():
    feed = Feed()
    rig = Rig(feed, et(2026, 12, 1, 19, 0))
    rig.step()
    rig.go_long()
    loss_before = rig.core.loss.snapshot(rig.now, {("arcus", "SPY-USD"): 700.0, ("lighter-rh", "SPY"): 700.0})
    # Arcus applies a 2-for-1 split: position doubles, price halves
    rig.arcus.inject_position("SPY-USD", 1.0)
    feed.body = payload(action("CA-S", "SPLIT", "APPLIED", 2, "2026-12-02", ratioNumerator=2,
                               ratioDenominator=1, splitTime="2026-12-02T01:05:03Z"))
    rig.tick(2 * 3600, px=350.0)
    rig.rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=rig.now)
    asyncio.run(rig.core.step())
    rescale = [e for e in rig.led.events("reconcile_adjust") if e.get("source") == "arcus_split"]
    assert len(rescale) == 1 and rescale[0]["action_id"] == "CA-S" and rescale[0]["ratio"] == 2.0
    assert rig.core.gate.level == L3  # value event while holding
    loss_after = rig.core.loss.snapshot(rig.now, {("arcus", "SPY-USD"): 350.0, ("lighter-rh", "SPY"): 700.0})
    assert abs(loss_after.campaign_loss - loss_before.campaign_loss) < 0.5  # only exit-cost drift, no split PnL
    rig.step(1, px=350.0)
    rig.rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=rig.now)
    rig.step(1, px=350.0)
    # RH leg (-1.0 old share) stays; Arcus 2.0 new shares already matches it at the split ratio,
    # so nothing is sold into a one-legged exposure and RH is never re-hedged
    assert abs(rig.led.inventory("SPY", "lighter-rh") + 1.0) < 1e-9
    assert abs(rig.led.inventory("SPY-USD", "arcus") - 2.0) < 1e-9
    assert rig.books_match()


# ------------------------------------------------------------------ adapters


def test_rh_adapter_tags_settlement_fill_and_reports_status():
    sys.path.insert(0, os.path.dirname(__file__))
    from test_maker_lighter_hedge import ACCOUNT, MARKET, venue
    v, base = venue()
    base.responses["/api/v1/orderBooks"] = {"order_books": [{"symbol": MARKET, "status": "active"}]}
    assert asyncio.run(v.market_status()) == "active"
    base.responses["/api/v1/trades"] = {"code": 200, "trades": [{
        "trade_id": 9, "trade_id_str": "settle-1", "type": "market-settlement", "market_id": 139,
        "size": "0.5", "price": "701", "usd_amount": "350.5", "taker_fee": "100",
        "ask_account_id": 999, "bid_account_id": ACCOUNT, "is_maker_ask": False,
        "timestamp": 1794000001000}]}
    fills, _ = asyncio.run(v.fetch_fills(MARKET, "ts:1794000000000"))
    assert [(f.coid, f.side, f.px, f.qty, f.fee) for f in fills] == [("market-settlement", "buy", 701.0, 0.5, 0.0)]
    assert asyncio.run(v.market_status()) == "market-settlement"


def test_rh_settlement_fill_is_tagged_even_when_the_order_is_known():
    """The fixed tag wins over the mapped core coid: the core spots settlements by coid."""
    sys.path.insert(0, os.path.dirname(__file__))
    from test_maker_lighter_hedge import ACCOUNT, MARKET, venue
    v, base = venue()
    v._by_coi[7] = "core-resting-7"
    base.responses["/api/v1/trades"] = {"code": 200, "trades": [{
        "trade_id": 10, "trade_id_str": "settle-2", "type": "market-settlement",
        "market_id": 139, "size": "0.5", "price": "701", "usd_amount": "350.5",
        "taker_fee": "100", "ask_account_id": 999, "bid_account_id": ACCOUNT,
        "client_order_id_str": "7", "is_maker_ask": False, "timestamp": 1794000001000}]}
    fills, _ = asyncio.run(v.fetch_fills(MARKET, "ts:1794000000000"))
    assert [f.coid for f in fills] == ["market-settlement"]


def test_arcus_adapter_reads_corporate_actions_for_its_market():
    sys.path.insert(0, os.path.dirname(__file__))
    from test_spy_venue_arcus import make_venue
    body = payload(action())
    v, tr, _ = make_venue((200, body))
    assert asyncio.run(v.corporate_actions()) == body
    assert tr.calls[-1][:2] == ("GET", "/v1/corporateActions/SPY-USD")


def test_split_already_absorbed_by_periodic_reconcile_is_not_booked_twice():
    feed = Feed()
    rig = Rig(feed, et(2026, 12, 1, 19, 0))
    rig.step()
    rig.go_long()
    rig.arcus.inject_position("SPY-USD", 1.0)
    split_ts = dt.datetime(2026, 12, 2, 1, 5, 3, tzinfo=UTC).timestamp()
    # a periodic reconcile saw the venue jump first and booked it
    rig.led.append("reconcile_adjust", ts=split_ts + 30, market="SPY-USD", venue="arcus",
                   source="periodic_reconcile", side="buy", qty=1.0, deviation=1.0)
    feed.body = payload(action("CA-S", "SPLIT", "APPLIED", 2, "2026-12-02", ratioNumerator=2,
                               ratioDenominator=1, splitTime="2026-12-02T01:05:03Z"))
    rig.tick(2 * 3600, px=350.0)
    rig.rh.set_top("SPY", bid=700.0, ask=700.1, notional=1e6, ts=rig.now)
    asyncio.run(rig.core.step())
    assert abs(rig.led.inventory("SPY-USD", "arcus") - 2.0) < 1e-9 and rig.books_match()
    assert rig.core.gate.level == L3


def test_event_window_forces_exit_even_without_a_hold_limit():
    from entropy_arb.maker.risk import Observation, RiskGate
    risk = {**_cfg()["risk"], "max_batch_hold_sec": None}
    gate = RiskGate(risk, 90.0, reduce_only_mode=True)
    gate.evaluate(Observation(now=100.0, ondo_book_ts=100.0, ondo_mid=700.0, hedge_mid=700.0,
                              ondo_down_since=None, hedge_down_since=None, reconciled_at=100.0,
                              errors={}, unhedged_usd=0.0, margin={}, liquidating=False,
                              has_position=True, force_exit=True))
    assert gate.hold_expired
