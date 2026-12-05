"""RiskGate: spec 6.3 conditions -> L1 / L2 / HALT, recovery and latching."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.risk import HALT, L0, L1, L2, L3, Observation, RiskGate  # noqa: E402

CFG = {"t_cool_sec": 60.0, "ondo_push_gap_sec": 10.0, "hedge_push_gap_sec": 5.0, "n_err": 3,
       "unhedged_alarm_usd": 1000.0, "t_hedge_timeout_sec": 10.0, "vol_1m_bps": 50.0,
       "vol_cool_sec": 300.0, "basis_dev_bps": 40.0, "basis_window_sec": 3600.0,
       "basis_cool_sec": 300.0, "margin_l2": 0.6, "t_force_sec": 300.0,
       "weekly_loss_usd": 100.0, "total_loss_usd": 300.0}


def obs(now, **kw):
    base = dict(now=now, ondo_book_ts=now, ondo_mid=1000.0, hedge_mid=1000.0,
                ondo_down_since=None, hedge_down_since=None, reconciled_at=now,
                errors={}, unhedged_usd=0.0, margin={}, liquidating=False)
    return Observation(**(base | kw))


def gate():
    return RiskGate(CFG, t_stale_book_sec=5.0)


def run(g, observations):
    changes = []
    for o in observations:
        changes += g.evaluate(o)
    return changes


def test_quiet_market_is_level_zero():
    g = gate()
    assert run(g, [obs(t) for t in range(0, 100, 5)]) == [] and g.level == L0


def test_stale_book_is_l1_and_recovers_only_after_t_cool():
    g = gate()
    (c,) = g.evaluate(obs(10.0, ondo_book_ts=4.0))           # 6 s old > 5 s
    assert (c.trigger, c.level, c.active, c.value, c.threshold) == ("stale_book", L1, True, 6.0, 5.0)
    assert g.level == L1
    g.evaluate(obs(11.0))                                     # fresh again: cooling
    g.evaluate(obs(70.0))
    assert g.level == L1                                      # 59 s clean < 60 s
    (c,) = g.evaluate(obs(71.5))
    assert (c.trigger, c.active) == ("stale_book", False) and g.level == L0


def test_stale_book_relapse_restarts_the_cool_down():
    g = gate()
    g.evaluate(obs(10.0, ondo_book_ts=4.0))
    g.evaluate(obs(40.0))
    g.evaluate(obs(50.0, ondo_book_ts=44.0))                 # stale again
    g.evaluate(obs(100.0))                                    # clean again from 100
    g.evaluate(obs(159.0))
    assert g.level == L1
    g.evaluate(obs(160.5))
    assert g.level == L0


def test_push_down_is_l1_until_reconnected_and_reconciled():
    g = gate()
    assert g.evaluate(obs(9.0, ondo_down_since=0.0)) == []    # 9 s < 10 s
    (c,) = g.evaluate(obs(11.0, ondo_down_since=0.0))
    assert (c.trigger, c.level, c.value) == ("push_down", L1, 11.0)
    g.evaluate(obs(20.0, reconciled_at=5.0))                  # back, but no reconcile since
    assert g.level == L1
    (c,) = g.evaluate(obs(21.0, reconciled_at=21.0))
    assert (c.trigger, c.active) == ("push_down", False) and g.level == L0


def test_hedge_push_gap_is_shorter():
    g = gate()
    (c,) = g.evaluate(obs(6.0, hedge_down_since=0.0))
    assert c.trigger == "push_down" and c.threshold == 5.0


def test_one_minute_move_on_either_venue_is_l1():
    g = gate()
    both = dict(ondo_mid=1006.0, hedge_mid=1006.0)            # basis unchanged
    run(g, [obs(0.0), obs(30.0, ondo_mid=1003.0, hedge_mid=1003.0)])
    (c,) = g.evaluate(obs(50.0, **both))                      # 60 bps inside a minute
    assert (c.trigger, c.level) == ("vol", L1) and round(c.value) == 60
    g.evaluate(obs(120.0, **both))                            # calm: window no longer spans the move
    g.evaluate(obs(400.0, **both))
    assert g.level == L1                                      # 280 s calm < 300 s
    g.evaluate(obs(421.0, **both))
    assert g.level == L0


def test_basis_away_from_its_rolling_median_is_l1():
    g = gate()
    run(g, [obs(float(t), ondo_mid=1001.0) for t in range(0, 600, 10)])  # basis +10 bps
    (c,) = g.evaluate(obs(600.0, ondo_mid=1005.1))           # +51 bps: 41 off the median
    assert (c.trigger, c.level) == ("basis", L1) and round(c.value) == 41


def test_consecutive_errors_unhedged_and_margin_are_l2_and_latch():
    g = gate()
    (c,) = g.evaluate(obs(1.0, errors={"lighter": 3}))
    assert (c.trigger, c.level, c.value, c.threshold) == ("api_errors", L2, 3, 3)
    g.evaluate(obs(1000.0))
    assert g.level == L2                                      # never recovers on its own

    g = gate()
    assert g.evaluate(obs(0.0, unhedged_usd=1500.0)) == []
    assert g.evaluate(obs(9.0, unhedged_usd=1500.0)) == []
    (c,) = g.evaluate(obs(10.5, unhedged_usd=1500.0))
    assert (c.trigger, c.level, c.value) == ("unhedged", L2, 1500.0)

    g = gate()
    g.evaluate(obs(0.0, unhedged_usd=1500.0))
    g.evaluate(obs(5.0))                                      # hedged in time: timer resets
    assert g.evaluate(obs(12.0, unhedged_usd=1500.0)) == [] and g.level == L0

    g = gate()
    (c,) = g.evaluate(obs(0.0, margin={"ondo": 0.3, "lighter": 0.65}))
    assert (c.trigger, c.level, c.value) == ("margin", L2, 0.65)


def test_liquidation_and_failed_startup_are_halt():
    g = gate()
    (c,) = g.evaluate(obs(0.0, liquidating=True))
    assert (c.trigger, c.level) == ("liquidation", HALT) and g.level == HALT
    g = gate()
    c = g.trip("startup_reconcile", 0.3, 0.001, now=0.0)
    assert c.level == HALT and g.level == HALT


def test_level_is_the_worst_active_condition():
    g = gate()
    g.evaluate(obs(10.0, ondo_book_ts=0.0, errors={"ondo": 3}))
    assert g.level == L2 and {t for t, _ in g.active()} == {"stale_book", "api_errors"}


def test_basis_needs_ten_minutes_of_history():
    g = gate()
    run(g, [obs(float(t), ondo_mid=1001.0) for t in range(0, 300, 10)])
    assert g.evaluate(obs(300.0, ondo_mid=1005.1)) == []      # only 5 min of history


def test_push_recovery_reconcile_is_requested_only_once_streams_are_back():
    g = gate()
    g.evaluate(obs(11.0, ondo_down_since=0.0, reconciled_at=None))
    assert not g.wants_reconcile
    g.evaluate(obs(12.0, reconciled_at=None))
    assert g.wants_reconcile


def test_still_unhedged_t_force_after_l2_is_l3_and_latches():
    g = gate()
    g.evaluate(obs(0.0, unhedged_usd=1500.0))
    (c,) = g.evaluate(obs(10.0, unhedged_usd=1500.0))
    assert c.level == L2
    assert g.evaluate(obs(309.0, unhedged_usd=1500.0)) == []
    (c,) = g.evaluate(obs(310.0, unhedged_usd=1500.0))
    assert (c.trigger, c.level, c.value, c.threshold) == ("hedge_failed", L3, 1500.0, 1000.0)
    g.evaluate(obs(1000.0))
    assert g.level == L3                                      # manual recovery only


def test_l2_without_lasting_exposure_is_not_l3():
    g = gate()
    g.evaluate(obs(0.0, margin={"ondo": 0.7}))
    assert g.evaluate(obs(400.0, unhedged_usd=500.0)) == [] and g.level == L2


def test_weekly_loss_is_l2_and_latches_without_auto_recovery():
    g = gate()
    (c,) = g.evaluate(obs(1.0, weekly_loss=101.0))
    assert (c.trigger, c.level, c.active, c.value, c.threshold) == (
        "weekly_loss", L2, True, 101.0, 100.0)
    assert g.evaluate(obs(1000.0, weekly_loss=0.0)) == [] and g.level == L2


def test_total_loss_is_l2_and_disables_the_strategy():
    g = gate()
    (c,) = g.evaluate(obs(1.0, total_loss=301.0))
    assert (c.trigger, c.level, c.value, c.threshold) == ("total_loss", L2, 301.0, 300.0)
    assert g.disabled
    assert g.evaluate(obs(2000.0)) == [] and g.level == L2 and g.disabled


def test_basis_median_for_the_guard_needs_a_minute_of_samples():
    g = gate()
    run(g, [obs(float(t), ondo_mid=1000.2) for t in range(59)])  # Ondo 2 bps over the hedge
    assert g.basis_median() is None
    run(g, [obs(59.0, ondo_mid=1000.2)])
    assert abs(g.basis_median() - 2.0) < 1e-6
