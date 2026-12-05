"""Maker config loader: strict schema, every key required."""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.config import ConfigError  # noqa: E402
from entropy_arb.maker.config import load_maker_config  # noqa: E402


GOOD = """
maker: {instance: t1, market: SNDK-USD.P, ledger: logs/maker.db}
capital: {side_usd: 3200, base_usd: 3200}
quote: {size_usd: 2000, pos_cap_usd: 6000, d_target_bps: 3, d_cap_bps: 4.5, d_min_bps: 2,
        d_max_bps: 4, ahead_depth_min_usd: 1000, t_stale_book_sec: 5,
        guard_cancel_bps: 1, guard_place_bps: 2}
lifecycle: {t_min_rest_sec: 5, min_reprice_bps: 0.5, n_reject: 3, t_backoff_sec: 60,
            qty_tol: 0, unknown_window_sec: 30}
core: {reconcile_sec: 30, reconcile_tol: 0.001}
risk: {t_cool_sec: 60, ondo_push_gap_sec: 10, hedge_push_gap_sec: 5, n_err: 3,
       unhedged_alarm_usd: 1000, t_hedge_timeout_sec: 10, vol_1m_bps: 50, vol_cool_sec: 300,
       basis_dev_bps: 40, basis_window_sec: 3600, basis_cool_sec: 300, margin_l2: 0.6,
       t_force_sec: 300, weekly_loss_usd: 40, total_loss_usd: 300}
loss: {ondo_exit_bps: 15, hedge_exit_bps: 5}
rate_limit: {ondo_per_sec: 30, lighter_per_sec: 10, pause_sec: 5}
sim: {qty_step: 0.001, min_notional_usd: 10, price_tick: 0.01}
hedge: {market: SNDK, slip_bps: 5, max_slip_bps: 25, push_confirm_sec: 10, idle_sync_sec: 10, book_ws_fills: true, unwind_slip_bps: 10}
sim_hedge: {qty_step: 0.0001, min_qty: 0.0035, min_notional_usd: 10, price_tick: 0.01,
            top_notional_usd: 500000}
window: {start_offset_sec: 300, t_end_buffer_sec: 1800, min_weekly_budget_usd: 2500,
         eligible_markets: [SNDK], eligible_count: 20, holidays: ["2026-11-26"],
         t_unwind_deadline_et: "15:30"}
replay: {depth_csv: logs/ondo-depth.csv, trades_csv: logs/t.csv, hedge_book_csv: logs/h.csv,
         schedule_json: logs/s.json}
"""


def write(text):
    path = os.path.join(tempfile.mkdtemp(), "maker.yaml")
    with open(path, "w") as f:
        f.write(text)
    return path


def test_config_loads_and_hash_is_stable_across_formatting():
    cfg, h = load_maker_config(write(GOOD))
    assert cfg["quote"]["size_usd"] == 2000
    assert load_maker_config(write(GOOD.replace("size_usd: 2000", "size_usd:   2000")))[1] == h
    assert load_maker_config(write(GOOD.replace("2000", "2001")))[1] != h


@pytest.mark.parametrize("text, msg", [
    (GOOD.replace("size_usd", "size_usdd"), "unknown config key"),
    (GOOD.replace("size_usd: 2000, ", ""), "missing config key 'quote.size_usd'"),
])
def test_config_rejects_unknown_and_missing_keys(text, msg):
    with pytest.raises(ConfigError, match=msg):
        load_maker_config(write(text))


def test_window_rejects_unquoted_dates_and_a_close_after_the_check():
    with pytest.raises(ConfigError, match="window.holidays"):
        load_maker_config(write(GOOD.replace('holidays: ["2026-11-26"]', "holidays: [2026-11-26]")))
    with pytest.raises(ConfigError, match="before the Sunday check"):
        load_maker_config(write(GOOD.replace("t_end_buffer_sec: 1800", "t_end_buffer_sec: 600")))


def test_unwind_deadline_must_be_hh_mm_inside_the_cash_session():
    for bad in ("15", "15:30:00", "17:00", "09:00"):
        with pytest.raises(ConfigError, match="t_unwind_deadline_et"):
            load_maker_config(write(GOOD.replace('t_unwind_deadline_et: "15:30"',
                                                 f't_unwind_deadline_et: "{bad}"')))


def test_capital_scales_every_usd_amount_by_side_over_base():
    cfg, _ = load_maker_config(write(GOOD.replace("side_usd: 3200", "side_usd: 800")))
    assert (cfg["quote"]["size_usd"], cfg["quote"]["pos_cap_usd"]) == (500, 1500)
    assert (cfg["risk"]["unhedged_alarm_usd"], cfg["risk"]["weekly_loss_usd"],
            cfg["risk"]["total_loss_usd"]) == (250, 10, 75)
    assert cfg["risk"]["margin_l2"] == 0.6 and cfg["quote"]["d_target_bps"] == 3  # ratios untouched
    assert cfg["quote"]["ahead_depth_min_usd"] == 1000  # market depth, not our capital


@pytest.mark.parametrize("old, new", [("side_usd: 3200", "side_usd: 0"),
                                      ("base_usd: 3200", "base_usd: -1"),
                                      ("side_usd: 3200", "side_usd: .inf")])
def test_capital_must_be_positive(old, new):
    with pytest.raises(ConfigError, match="capital"):
        load_maker_config(write(GOOD.replace(old, new)))


def test_capital_too_small_for_the_venue_minimum_is_rejected():
    load_maker_config(write(GOOD.replace("side_usd: 3200", "side_usd: 32")))  # size $20 = 2x $10 min
    with pytest.raises(ConfigError, match="min_notional_usd"):  # size $19.375 leaves no rounding room
        load_maker_config(write(GOOD.replace("side_usd: 3200", "side_usd: 31")))


def test_guard_place_line_below_the_cancel_line_is_refused():
    with pytest.raises(ConfigError, match="guard_place_bps must be >= guard_cancel_bps"):
        load_maker_config(write(GOOD.replace("guard_place_bps: 2", "guard_place_bps: 0.5")))


def test_stage2_optional_keys_default_cleanly_validate_and_scale():
    cfg, h_omitted = load_maker_config(write(GOOD))
    assert (cfg["quote"]["fair_center"], cfg["quote"]["fair_source"]) == (False, "mid")
    assert (cfg["hedge"]["direct_push_hedge"], cfg["hedge"]["proxy"], cfg["hedge"]["band_usd"]) == (False, "", 0.0)

    with_defaults = GOOD.replace(
        "guard_place_bps: 2}",
        "guard_place_bps: 2, fair_center: false, fair_source: mid}",
    ).replace(
        "unwind_slip_bps: 10}",
        'unwind_slip_bps: 10, direct_push_hedge: false, proxy: "", band_usd: 0.0}',
    )
    assert load_maker_config(write(with_defaults))[1] == h_omitted

    scaled, _ = load_maker_config(write(
        GOOD.replace("side_usd: 3200", "side_usd: 800").replace(
            "unwind_slip_bps: 10}", "unwind_slip_bps: 10, band_usd: 400.0}"
        )
    ))
    assert scaled["hedge"]["band_usd"] == 100.0

    for bad_yaml, match in (
        (GOOD.replace("guard_place_bps: 2}", "guard_place_bps: 2, fair_centr: true}"), "unknown config key"),
        (GOOD.replace("guard_place_bps: 2}", "guard_place_bps: 2, fair_source: vwap}"), "fair_source"),
        (GOOD.replace("unwind_slip_bps: 10}", 'unwind_slip_bps: 10, proxy: "ftp://bad"}'), "hedge.proxy"),
        (GOOD.replace("unwind_slip_bps: 10}", "unwind_slip_bps: 10, band_usd: -1.0}"), "hedge.band_usd"),
        (GOOD.replace("unwind_slip_bps: 10}", "unwind_slip_bps: 10, band_usd: 1000.0}"), "unhedged_alarm_usd"),
    ):
        with pytest.raises(ConfigError, match=match):
            load_maker_config(write(bad_yaml))

    live_cfg = os.path.join(os.path.dirname(__file__), "..", "live", "config-maker.yaml")
    if os.path.exists(live_cfg):
        live, _ = load_maker_config(live_cfg)
        assert live["quote"]["fair_center"] is False and live["hedge"]["band_usd"] == 0.0


def test_lighter_burst_defaults_to_one_seconds_worth_and_must_be_at_least_one():
    cfg, _ = load_maker_config(write(GOOD))
    assert cfg["rate_limit"]["lighter_burst"] == 10
    rl = "rate_limit: {ondo_per_sec: 30, lighter_per_sec: 10, pause_sec: 5}"
    cfg, _ = load_maker_config(write(GOOD.replace(rl, rl[:-1] + ", lighter_burst: 8}")))
    assert cfg["rate_limit"]["lighter_burst"] == 8
    with pytest.raises(ConfigError, match="lighter_burst"):
        load_maker_config(write(GOOD.replace(rl, rl[:-1] + ", lighter_burst: 0.5}")))
