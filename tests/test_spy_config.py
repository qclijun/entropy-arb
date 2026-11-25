"""SPY config loader (ticket 01): strict schema, capital scaling, path resolution."""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.config import ConfigError  # noqa: E402
from entropy_arb.maker.config import load_spy_config, spy_boost_window  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
GOOD = """
maker: {instance: spy1, market: SPY-USD, ledger: logs/spy-replay.db}
capital: {side_usd: 1000, base_usd: 1000}
quote: {size_usd: 2000, pos_cap_usd: 2000, t_stale_book_sec: 90}
lifecycle: {t_min_rest_sec: 60, min_reprice_bps: 2, n_reject: 3, t_backoff_sec: 60,
            qty_tol: 0, unknown_window_sec: 300}
core: {reconcile_sec: 30, reconcile_tol: 0.001, reconcile_tol_hedge: 0.01,
       passive_multiplier: 1, hedge_multiplier: 1}
risk: {t_cool_sec: 60, arcus_push_gap_sec: 10, hedge_push_gap_sec: 5, n_err: 3,
       unhedged_alarm_usd: 500, t_hedge_timeout_sec: 10, vol_1m_bps: 24, vol_cool_sec: 300,
       basis_dev_bps: 10, basis_window_sec: 3600, basis_cool_sec: 300, margin_l2: 0.6,
       t_force_sec: 120, daily_loss_limit_usd: 20, campaign_loss_limit_usd: 150,
       max_opening_wear_usd: 2.0, max_batch_hold_sec: 900, unattributed_loss_usd: 3}
provenance: {source: spy-maker.params.yaml, max_opening_wear_usd: a, max_batch_hold_sec: b,
             min_reprice_bps: c, t_min_rest_sec: d, vol_1m_bps: e, basis_dev_bps: f}
boost_window: {verified: false, source: "", verified_at: "", sessions: []}
corporate: {refresh_sec: 60, max_age_sec: 300, market_holidays: ["2026-11-26"], reviewed_action_ids: []}
loss: {arcus_maker_fee_bps: 0, arcus_exit_bps: 2.25, hedge_exit_bps: 0}
rate_limit: {arcus_per_sec: 10, rh_per_sec: 1.0, pause_sec: 5}
sim: {qty_step: 0.001, min_qty: 0.001, min_notional_usd: 5, price_tick: 0.01}
hedge: {market: SPY, slip_bps: 5, push_confirm_sec: 5, unknown_settle_sec: 5, unwind_slip_bps: 15}
sim_hedge: {qty_step: 0.01, min_qty: 0.01, min_notional_usd: 10, price_tick: 0.01}
replay: {depth_csv: logs/spy-depth.csv, trades_csv: logs/spy-trades.csv}
"""


def write(text):
    path = os.path.join(tempfile.mkdtemp(), "spy.yaml")
    with open(path, "w") as f:
        f.write(text)
    return path


def test_example_yaml_loads_and_hash_is_stable_across_formatting():
    cfg, h = load_spy_config(os.path.join(ROOT, "spy-maker.example.yaml"))
    assert cfg["maker"]["market"] == "SPY-USD"
    assert cfg["quote"]["size_usd"] == 2000
    good, h1 = load_spy_config(write(GOOD))
    assert good["risk"]["daily_loss_limit_usd"] == 20
    _, h2 = load_spy_config(write(GOOD.replace("size_usd: 2000", "size_usd:   2000")))
    assert h1 == h2 and h != h1  # provenance text differs
    skip = ("provenance", "maker", "replay", "corporate")  # provenance text and resolved paths differ
    assert {k: v for k, v in cfg.items() if k not in skip} == \
        {k: v for k, v in good.items() if k not in skip}
    _, h3 = load_spy_config(write(GOOD.replace("size_usd: 2000", "size_usd: 2001")))
    assert h3 != h1


@pytest.mark.parametrize("text, msg", [
    (GOOD.replace("size_usd", "size_usdd"), "unknown config key"),
    (GOOD.replace("size_usd: 2000, ", ""), "missing config key 'quote.size_usd'"),
])
def test_spy_config_rejects_unknown_and_missing_keys(text, msg):
    with pytest.raises(ConfigError, match=msg):
        load_spy_config(write(text))


def test_capital_scales_spy_usd_amounts_only():
    cfg, _ = load_spy_config(write(GOOD.replace("side_usd: 1000", "side_usd: 500")))
    assert (cfg["quote"]["size_usd"], cfg["quote"]["pos_cap_usd"]) == (1000, 1000)
    assert (cfg["risk"]["unhedged_alarm_usd"], cfg["risk"]["daily_loss_limit_usd"],
            cfg["risk"]["campaign_loss_limit_usd"],
            cfg["risk"]["max_opening_wear_usd"], cfg["risk"]["unattributed_loss_usd"]) == (250, 10, 75, 1.0, 1.5)
    assert cfg["risk"]["margin_l2"] == 0.6 and cfg["risk"]["vol_1m_bps"] == 24
    assert cfg["lifecycle"]["t_min_rest_sec"] == 60


@pytest.mark.parametrize("old, new", [("side_usd: 1000", "side_usd: 0"),
                                      ("base_usd: 1000", "base_usd: -1"),
                                      ("side_usd: 1000", "side_usd: .inf")])
def test_spy_capital_must_be_positive(old, new):
    with pytest.raises(ConfigError, match="capital"):
        load_spy_config(write(GOOD.replace(old, new)))


def test_spy_capital_too_small_for_venue_minimum_is_rejected():
    load_spy_config(write(GOOD.replace("side_usd: 1000", "side_usd: 10")))   # size $20 = 2x $10 min
    with pytest.raises(ConfigError, match="min_notional_usd"):
        load_spy_config(write(GOOD.replace("side_usd: 1000", "side_usd: 9")))


@pytest.mark.parametrize("old, new, match", [
    ("unknown_settle_sec: 5", "unknown_settle_sec: 0", "unknown_settle_sec"),
    ("rh_per_sec: 1.0", "rh_per_sec: 0", "rh_per_sec"),
    ("pause_sec: 5", "pause_sec: -1", "pause_sec"),
])
def test_spy_hedge_and_rate_limit_validation(old, new, match):
    with pytest.raises(ConfigError, match=match):
        load_spy_config(write(GOOD.replace(old, new)))


@pytest.mark.parametrize("old, new", [
    ("max_opening_wear_usd: 2.0", "max_opening_wear_usd: null"),
    ("max_batch_hold_sec: 900", "max_batch_hold_sec: 0"),
    ("min_reprice_bps: 2", "min_reprice_bps: null"),
    ("t_min_rest_sec: 60", "t_min_rest_sec: .nan"),
    ("vol_1m_bps: 24", "vol_1m_bps: null"),
    ("basis_dev_bps: 10", "basis_dev_bps: -1"),
    ("vol_1m_bps: e", 'vol_1m_bps: " "'),
    ("source: spy-maker.params.yaml", "source: ''"),
])
def test_spy_sampled_params_and_provenance_must_be_set(old, new):
    with pytest.raises(ConfigError):
        load_spy_config(write(GOOD.replace(old, new)))


SESSION = '{tz: America/New_York, start: "09:30", end: "16:00", weekdays: [0, 1, 2, 3, 4], holidays: ["2026-11-26"]}'


def test_boost_window_fails_closed_until_verified_with_record():
    import datetime as dt
    from zoneinfo import ZoneInfo
    rth = dt.datetime(2026, 11, 25, 10, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
    cfg, _ = load_spy_config(os.path.join(ROOT, "spy-maker.example.yaml"))
    assert not spy_boost_window(cfg).is_open(rth)  # example ships unverified

    unverified = GOOD.replace("sessions: []", f"sessions: [{SESSION}]")
    assert not spy_boost_window(load_spy_config(write(unverified))[0]).is_open(rth)

    verified = unverified.replace(
        'verified: false, source: "", verified_at: ""',
        'verified: true, source: "arcus campaign page", verified_at: "2026-11-25"')
    win = spy_boost_window(load_spy_config(write(verified))[0])
    assert win.is_open(rth)
    assert not win.is_open(rth + 86400)  # holiday
    assert not win.is_open(rth + 7 * 3600)  # 17:00 ET

    for bad in (verified.replace('source: "arcus campaign page"', 'source: ""'),
                verified.replace(f"sessions: [{SESSION}]", "sessions: []"),
                verified.replace('start: "09:30"', 'start: "9h"'),
                verified.replace("America/New_York", "Mars/Base"),
                verified.replace('end: "16:00"', 'end: "09:30"'),
                verified.replace('"2026-11-26"', '"2026/11/26"'),
                verified.replace("weekdays: [0, 1, 2, 3, 4]", "weekdays: []"),
                verified.replace("weekdays: [0, 1, 2, 3, 4]", "weekdays: [true]")):
        with pytest.raises(ConfigError):
            load_spy_config(write(bad))


@pytest.mark.parametrize("old, new", [
    ("max_age_sec: 300", "max_age_sec: 30"),
    ("refresh_sec: 60", "refresh_sec: 0"),
    ('market_holidays: ["2026-11-26"]', 'market_holidays: ["Nov 26"]'),
    ('market_holidays: ["2026-11-26"]', "market_holidays: [2026-11-26]"),
    ("reviewed_action_ids: []", 'reviewed_action_ids: [""]'),
])
def test_spy_corporate_section_is_validated(old, new):
    with pytest.raises(ConfigError):
        load_spy_config(write(GOOD.replace(old, new)))


def test_spy_corporate_watch_built_from_config():
    from entropy_arb.maker.config import spy_corporate_watch
    cfg, _ = load_spy_config(os.path.join(ROOT, "spy-maker.example.yaml"))
    w = spy_corporate_watch(cfg, None, None)
    assert w.market == "SPY-USD" and "2026-12-25" in w.holidays and w.max_age_sec == 300
