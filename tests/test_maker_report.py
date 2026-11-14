"""Weekly report (spec 7.6): the itemised P&L must tie to the ledger's loss figure.

The hand-computed ledger below is the reference: fills on both legs, a fee, two
funding settlements, a reconcile adjustment, an exit cost and a hedge intent's
mid. The report's items must sum to `loss.net_value` for the same window, and the
reward must stay outside that loss.
"""
import csv
import datetime as dt
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker import report as weekly  # noqa: E402
from entropy_arb.maker import rewards  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.loss import Leg  # noqa: E402
from entropy_arb.maker.report import Report, build  # noqa: E402
from entropy_arb.maker.rewards import BINS  # noqa: E402

ONDO, HEDGE = "SNDK-USD.P", "SNDK"
WEEK = rewards.reward_week_start(dt.datetime(2026, 11, 3, tzinfo=dt.UTC).timestamp())
T0 = WEEK + 3600
LEGS = (Leg("ondo", ONDO, 15.0), Leg("lighter", HEDGE, 5.0))
MARKS = {("ondo", ONDO): 1002.0, ("lighter", HEDGE): 1000.0}


def fill(led, at, venue, market, side, px, qty, fee=0.0, coid="c", fill_id=None):
    led.append("fill", ts=at, venue=venue, market=market, coid=coid,
               fill_id=fill_id or f"{venue}-{at}-{side}-{qty}", side=side, px=px, qty=qty, fee=fee)


def ledger(hedge_mid=1004.0):
    led = Ledger(":memory:")
    mid = {} if hedge_mid is None else {"mid": hedge_mid}
    led.append("intent", ts=T0, market=HEDGE, venue="lighter", coid="h1", action="place",
               side="sell", px=1003.5, qty=1.0, ioc=True, **mid)
    fill(led, T0, "ondo", ONDO, "buy", 1000.0, 1.0, fee=0.5, coid="o1")
    fill(led, T0 + 1, "lighter", HEDGE, "sell", 1003.0, 1.0, coid="h1")
    led.append("reconcile_adjust", ts=T0 + 2, market=ONDO, venue="ondo", side="buy", qty=0.1)
    led.book_funding("ondo", "f1", ts=T0 + 3, market=ONDO, amount=0.25)
    led.book_funding("lighter", "f2", ts=T0 + 4, market=HEDGE, amount=-0.10)
    led.append("run", ts=T0, instance="sndk1", config_hash="cfghash", commit="deadbeef")
    led.append("risk_level", ts=T0 + 5, market=ONDO, trigger="vol", level="L1", active=True,
               value=55.0, threshold=50.0)
    led.append("risk_level", ts=T0 + 6, market=ONDO, trigger="vol", level="L1", active=False,
               value=3.0, threshold=50.0)
    led.append("risk_level", ts=T0 + 7, market=ONDO, trigger="hedge_timeout", level="L2",
               active=True, value=1200.0, threshold=1000.0)
    led.append("risk_level", ts=T0 + 8, market="DRAM-USD.P", trigger="vol", level="L1",
               active=True, value=99.0, threshold=50.0)
    return led


def weekly_report(led=None, **over):
    kw = dict(week_start=WEEK, week_end=WEEK + rewards.WEEK, legs=LEGS, marks=MARKS,
              hedge_venue="lighter")
    kw.update(over)
    return build(led if led is not None else ledger(), **kw)


def test_items_sum_to_the_ledger_loss_figure():
    r = weekly_report()
    # ondo: cash -1000 + (1.0 filled + 0.1 reconciled) * mark 1002
    assert r.inventory_pnl == pytest.approx(-1000.0 + 1.1 * 1002.0)
    # lighter: cash +1003 - 1.0 * mark 1000; the sell printed 1.0 under the mid
    assert r.hedge_slippage == pytest.approx(1.0)
    assert r.basis_pnl == pytest.approx(3.0 + 1.0)
    assert r.fees == {"ondo": 0.5, "lighter": 0.0}
    assert r.funding == {"ondo": 0.25, "lighter": -0.10}
    assert r.exit_cost == pytest.approx(1.1 * 1002.0 * 15 / 1e4 + 1000.0 * 5 / 1e4)
    assert r.net_value == pytest.approx(102.3967)
    assert r.components_total == pytest.approx(r.net_value)
    assert abs(r.difference) < 1e-9
    assert r.loss == 0.0 and r.slippage_unattributed == 0


def test_reward_stays_out_of_the_loss_and_below_half_is_red():
    r = weekly_report(reward_usd=4.9, simulated_usd=10.0)
    assert r.ratio == pytest.approx(0.49) and r.recalibrate
    assert r.net_value == pytest.approx(102.3967)  # unchanged by the reward
    assert r.net_with_reward == pytest.approx(102.3967 + 4.9)
    half = weekly_report(reward_usd=5.0, simulated_usd=10.0)
    assert not half.recalibrate  # "below half", not "at half"


def test_a_losing_week_reports_the_loss_on_the_spec_6_3_basis():
    led = Ledger(":memory:")
    fill(led, T0, "ondo", ONDO, "buy", 1000.0, 1.0)
    r = build(led, week_start=WEEK, week_end=WEEK + rewards.WEEK, legs=LEGS,
              hedge_venue="lighter", marks={("ondo", ONDO): 990.0})
    exit_cost = 990.0 * 15 / 1e4
    assert r.net_value == pytest.approx(-10.0 - exit_cost)
    assert r.loss == pytest.approx(10.0 + exit_cost)
    assert r.components_total == pytest.approx(r.net_value)
    assert r.net_with_reward == pytest.approx(r.net_value)  # no reward given


def test_hedge_fills_without_a_mid_keep_their_slippage_in_the_basis_line():
    # a ledger written before the hedger recorded the mid on the IOC intent
    r = weekly_report(led=ledger(hedge_mid=None))
    assert r.hedge_slippage == 0.0 and r.slippage_unattributed == 1
    assert r.basis_pnl == pytest.approx(3.0)  # the whole hedge P&L stays in basis
    assert r.components_total == pytest.approx(r.net_value)


def test_only_the_window_is_counted():
    led = ledger()
    fill(led, WEEK - 1, "ondo", ONDO, "buy", 900.0, 5.0, fee=9.0)       # before the week
    fill(led, WEEK + rewards.WEEK, "ondo", ONDO, "buy", 900.0, 5.0)     # at the end: next week
    r = build(led, week_start=WEEK, week_end=WEEK + rewards.WEEK, legs=LEGS,
              hedge_venue="lighter", marks=MARKS)
    assert r.fees["ondo"] == 0.5  # neither the pre-week nor the next-week fee is counted
    assert r.components_total == pytest.approx(r.net_value)


def test_a_carried_position_keeps_its_mark_to_market_move():
    led = Ledger(":memory:")
    fill(led, WEEK - 3600, "ondo", ONDO, "buy", 1000.0, 1.0)  # carried into the week
    r = build(led, week_start=WEEK, week_end=WEEK + rewards.WEEK, legs=LEGS,
              hedge_venue="lighter", marks={("ondo", ONDO): 1010.0})
    exit_cost = 1010.0 * 15 / 1e4 - 1000.0 * 15 / 1e4
    assert r.inventory_pnl == pytest.approx(10.0)  # start mark 1000, end mark 1010
    assert r.net_value == pytest.approx(10.0 - exit_cost)
    assert r.components_total == pytest.approx(r.net_value)


def test_risk_events_and_runs_are_windowed_and_summarised():
    r = weekly_report()
    assert [e.trigger for e in r.risk_events] == ["vol", "vol", "hedge_timeout"]
    assert all(e.trigger != "vol" or e.value != 99.0 for e in r.risk_events)  # other market
    assert [(run.instance, run.commit) for run in r.runs] == [("sndk1", "deadbeef")]
    text = weekly.render(r, current_k=0.0)
    assert "risk events (3: L1 2, L2 1)" in text
    assert "L1 vol: 1 on / 1 off" in text
    assert "L2 hedge_timeout on value 1200" in text
    assert "deadbeef" in text and "net trading P&L" in text and "agrees" in text


def test_the_report_text_flags_a_red_ratio_and_names_the_missing_simulation():
    red = weekly.render(weekly_report(reward_usd=1.0, simulated_usd=10.0), current_k=0.0)
    assert "[RED] below half the simulation" in red
    blank = weekly.render(weekly_report(), current_k=0.0)
    assert "reward simulated" in blank and "n/a" in blank


# ------------------------------------------------------------------ one command

def _write_depth(path, rows=60):
    cols = ["time_utc", "market", "mid", "spread_bps"] + [
        f"{s}_{c}" for s in ("bid", "ask") for c, _, _ in BINS]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for i in range(rows):
            ts = dt.datetime.fromtimestamp(WEEK + 60 * i, dt.UTC).isoformat()
            w.writerow([ts, "SNDK", "1000", "2"] + [0.0] * 14)


def _write_ledger(path):
    led = Ledger(str(path))
    led.append("intent", ts=WEEK, market=ONDO, venue="ondo", coid="q1", action="place",
               side="buy", px=999.7, qty=5.0, reduce_only=False)
    fill(led, T0, "ondo", ONDO, "buy", 1000.0, 1.0, fee=0.5, coid="o1")
    led.append("run", ts=T0, instance="sndk1", config_hash="cfghash", commit="deadbeef")
    led.close()


def test_cli_writes_the_report_and_the_json(tmp_path, capsys):
    root = os.path.join(os.path.dirname(__file__), "..")
    depth, led = tmp_path / "depth.csv", tmp_path / "ledger.db"
    _write_depth(depth)
    _write_ledger(led)
    out = tmp_path / "report.json"
    code = weekly.main(["--config", os.path.join(root, "maker.example.yaml"),
                        "--week", "2026-11-03", "--ledger", str(led), "--depth-csv", str(depth),
                        "--actual", "1", "--market-budget", "5625", "--json", str(out),
                        "--ondo-mark", "1000"])
    text = capsys.readouterr().out
    assert code == 0
    assert "net trading P&L" in text and "agrees" in text
    assert "[RED] below half the simulation" in text
    assert "lower bound" in text  # 60 of 10080 minutes sampled
    data = json.loads(out.read_text())
    assert data["difference"] == pytest.approx(0.0, abs=1e-9)
    assert data["components_total"] == pytest.approx(data["net_value"])
    assert data["recalibrate"] is True and data["ratio"] < 0.5
    assert data["simulated_coverage"] == pytest.approx(60 / 10080)
    assert data["runs"][0]["commit"] == "deadbeef"


def test_cli_without_depth_samples_leaves_the_simulation_blank(tmp_path, capsys):
    root = os.path.join(os.path.dirname(__file__), "..")
    led = tmp_path / "ledger.db"
    _write_ledger(led)
    code = weekly.main(["--config", os.path.join(root, "maker.example.yaml"),
                        "--week", "2026-11-03", "--ledger", str(led),
                        "--depth-csv", str(tmp_path / "missing.csv"), "--actual", "1"])
    text = capsys.readouterr().out
    assert code == 0
    assert "reward simulated" in text and "n/a" in text
    assert "[RED]" not in text
