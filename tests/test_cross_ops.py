import asyncio

import pytest

from entropy_arb.cross import ops
from entropy_arb.maker.ledger import Ledger


def ledger(tmp_path):
    return Ledger(str(tmp_path / "x.sqlite"))


@pytest.mark.parametrize("ev, want", [
    ({"kind": "halt", "reason": "levelling arcus", "pos": {"q1": 1.0, "q2": 2.0}}, "HALT: levelling arcus (q1 1.0, q2 2.0)"),
    ({"kind": "level", "done": 1.0, "excess": 1.0, "venue": "arcus"}, "flattened 1.0 of 1.0 on arcus"),
    ({"kind": "open", "degraded": True, "edge_filled_bps": 3.0, "edge_bps": 16.0, "side": -1}, "degraded open: 3.0bp"),
    ({"kind": "alert", "closing_sec": 61.2, "q1": 1.0, "q2": 1.0}, "still closing after 61s"),
    ({"kind": "block", "why": "day loss $10.50"}, "no new opens: day loss $10.50"),
    ({"kind": "stale", "leg": "arcus.ANT", "sec": 31}, "arcus.ANT: no usable book (stale, thin or crossed) for 31s"),
    ({"kind": "refused", "reason": "venues disagree"}, "not started: venues disagree"),
    ({"kind": "start", "mode": "paper", "entry_bps": 15.0}, "started (paper, entry 15.0bp)"),
    ({"kind": "stop", "q1": 2.0, "q2": 2.0}, "stopped holding q1 2.0, q2 2.0"),
    ({"kind": "stop", "q1": 0.0, "q2": 1.5}, "stopped holding q1 0.0, q2 1.5"),       # a naked second leg
])
def test_each_alert_worthy_event_has_a_message(ev, want):
    assert want in ops.alert_text({"market": "ANT", **ev})


@pytest.mark.parametrize("ev", [{"kind": "open", "degraded": False}, {"kind": "tick"}, {"kind": "round"},
                                {"kind": "leg"}, {"kind": "alert_failed"}])
def test_routine_events_send_nothing(ev):
    assert ops.alert_text({"market": "ANT", **ev}) is None


def test_a_failed_send_is_booked_and_the_rest_still_go_out(tmp_path):
    led = ledger(tmp_path)
    led.append("tick", ts=1.0, ticks=60, valid=60)
    since = led.events()[-1]["seq"]
    for why in ("a", "b"):
        led.append("block", ts=2.0, market="ANT", why=why)
        led.append("tick", ts=2.0, market="ANT", ticks=60, valid=60)     # routine: never sent
    sent = []

    async def send(text):
        if "a" in text.split(": ")[-1]:
            raise RuntimeError("telegram 502")
        sent.append(text)
    al = ops.Alerts(led, send, since)
    asyncio.run(al.drain())
    assert sent == ["xlive ANT no new opens: b"]
    (f,) = led.events("alert_failed")
    assert f["error"] == "telegram 502"
    asyncio.run(al.drain())                                              # nothing twice, failures not re-sent
    assert sent == ["xlive ANT no new opens: b"]


def test_no_sender_configured_sends_nothing_and_fails_nothing(tmp_path):
    led = ledger(tmp_path)
    led.append("block", ts=2.0, market="ANT", why="x")
    asyncio.run(ops.Alerts(led, None, 0).drain())
    assert led.events("alert_failed") == []


def test_a_stale_leg_is_reported_once_after_30s_and_again_after_it_recovers():
    st = ops.Stale(1000)
    got = [st.seen(t, False) for t in range(1001, 1040)]
    assert [g for g in got if g] == [31] and got.index(31) == 30         # at t = 1031
    assert st.seen(1040, True) is None
    assert [g for g in (st.seen(t, False) for t in range(1041, 1080)) if g] == [31]


def test_the_summary_counts_one_mode_over_the_day(tmp_path):
    led = ledger(tmp_path)
    for paper in (True, False):
        led.append("round", ts=100.0, usd=-1.5, paper=paper)
        led.append("open", ts=90.0, degraded=True, paper=paper)
    led.append("round", ts=50.0, usd=9.0, paper=True)                   # before the day
    led.append("open", ts=95.0, degraded=False, paper=True)
    led.append("tick", ts=110.0, ticks=60, valid=45, paper=True)
    led.append("tick", ts=170.0, ticks=60, valid=60, paper=True)
    led.append("block", ts=120.0, why="x", paper=True)
    s = ops.summary(led, 60.0, 200.0, paper=True)
    assert s == {"rounds": 1, "usd": -1.5, "opens": 2, "degraded": 1, "blocks": 1, "halts": 0, "valid": 105 / 120}
    assert "1 rounds $-1.50, 2 opens (1 degraded)" in ops.alert_text(
        {"kind": "summary", "market": "ANT", "mode": "paper", "ts": 200.0, **s})


def test_status_reads_run_state_position_and_today_from_the_ledger(tmp_path):
    led = ledger(tmp_path)
    assert ops.status_text(led, 0) == "never started"
    day = 1796169600
    led.append("start", ts=day + 10, market="ANT", mode="live")
    led.append("tick", ts=day + 60, ticks=60, valid=60, paper=False)
    led.append("open", ts=day + 70, paper=False, state={"side": -1}, pos={"q1": 4.0, "q2": 4.0, "closing": None})
    led.append("round", ts=day + 80, paper=False, usd=-2.0, state={"side": 0},
               pos={"q1": 0.0, "q2": 0.0, "closing": None})
    led.append("round", ts=day - 80, paper=False, usd=-9.0)            # yesterday (UTC)
    text = ops.status_text(led, day + 90)
    assert "live ANT running" in text and "last minute tick 30s ago" in text
    assert "side +0, q1 0.0, q2 0.0" in text and "today (UTC) live: 1 rounds $-2.00" in text
    assert "not running (no stop recorded)" in ops.status_text(led, day + 60 + 120)   # crashed: ticks ended
    led.append("level", ts=day + 92, paper=False, state={"side": 1},
               pos={"q1": 1.0, "q2": 1.0, "closing": {"reason": "flatten"}})
    assert "side +1, q1 1.0, q2 1.0, closing (flatten)" in ops.status_text(led, day + 93)
    led.append("stop", ts=day + 95, market="ANT")
    assert "live ANT stopped" in ops.status_text(led, day + 99)


def test_a_summary_day_runs_from_09_00_shanghai():
    t9 = 1796173200                                                      # 2026-12-02 01:00 UTC = 09:00 CST
    assert ops.summary_day(t9 - 1) + 1 == ops.summary_day(t9) == ops.summary_day(t9 + 86399)
    assert ops.summary_day(t9 + 7) > ops.summary_day(t9 - 3)             # a skipped 09:00:00 tick still rolls
