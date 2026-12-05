"""Maker config: strict YAML schema, every key required (no silent defaults)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
from typing import Any, Dict, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from entropy_arb.config import ConfigError, _resolve_data_path, _validate
from entropy_arb.maker.corporate import CorporateWatch
from entropy_arb.maker.strategy_spy import SAMPLED_PARAMS
from entropy_arb.maker.window import (CASH_CLOSE, CASH_OPEN, CHECK_BEFORE_SWITCH_SEC, BoostSession,
                                      BoostWindow, parse_hhmm)

SCHEMA: Dict[str, Any] = {
    "maker": {"instance": str, "market": str, "ledger": str},
    # side_usd = capital per venue; the USD amounts below are written for base_usd
    "capital": {"side_usd": float, "base_usd": float},
    "quote": {"size_usd": float, "pos_cap_usd": float, "d_target_bps": float, "d_cap_bps": float,
              "d_min_bps": float, "d_max_bps": float, "ahead_depth_min_usd": float,
              "t_stale_book_sec": float, "guard_cancel_bps": float, "guard_place_bps": float},
    "lifecycle": {"t_min_rest_sec": float, "min_reprice_bps": float, "n_reject": int,
                  "t_backoff_sec": float, "qty_tol": float, "unknown_window_sec": float},
    "core": {"reconcile_sec": float, "reconcile_tol": float},
    "risk": {"t_cool_sec": float, "ondo_push_gap_sec": float, "hedge_push_gap_sec": float,
             "n_err": int, "unhedged_alarm_usd": float, "t_hedge_timeout_sec": float,
             "vol_1m_bps": float, "vol_cool_sec": float, "basis_dev_bps": float,
             "basis_window_sec": float, "basis_cool_sec": float, "margin_l2": float,
             "t_force_sec": float, "weekly_loss_usd": float, "total_loss_usd": float},
    "loss": {"ondo_exit_bps": float, "hedge_exit_bps": float},
    "rate_limit": {"ondo_per_sec": float, "lighter_per_sec": float, "pause_sec": float},
    "sim": {"qty_step": float, "min_notional_usd": float, "price_tick": float},
    "hedge": {"market": str, "slip_bps": float, "max_slip_bps": float, "push_confirm_sec": float,
              "idle_sync_sec": float, "book_ws_fills": bool, "unwind_slip_bps": float},
    "sim_hedge": {"qty_step": float, "min_qty": float, "min_notional_usd": float,
                  "price_tick": float, "top_notional_usd": float},
    "window": {"start_offset_sec": float, "t_end_buffer_sec": float, "min_weekly_budget_usd": float,
               "eligible_markets": list, "eligible_count": int, "holidays": list,
               "t_unwind_deadline_et": str},
    "replay": {"depth_csv": str, "trades_csv": str, "hedge_book_csv": str, "schedule_json": str},
}

# Amounts that scale with our capital; bps, seconds, ratios and market-side USD
# (ahead depth, incentive budget, sim book) do not.
CAPITAL_SCALED = (("quote", "size_usd"), ("quote", "pos_cap_usd"), ("hedge", "band_usd"),
                  ("risk", "unhedged_alarm_usd"), ("risk", "weekly_loss_usd"),
                  ("risk", "total_loss_usd"))

OPTIONAL_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "quote": {
        "fair_center": False,
        "fair_source": "mid",
        "skew_bps": 0.0,
    },
    "hedge": {
        "direct_push_hedge": False,
        "proxy": "",
        "band_usd": 0.0,
    },
}

OPTIONAL_SCHEMA: Dict[str, Dict[str, Any]] = {
    "quote": {"fair_center": bool, "fair_source": str, "skew_bps": float},
    "hedge": {"direct_push_hedge": bool, "proxy": str, "band_usd": float},
    "rate_limit": {"lighter_burst": float},
}

FULL_SCHEMA: Dict[str, Any] = {
    sec: ({**fields, **OPTIONAL_SCHEMA[sec]} if sec in OPTIONAL_SCHEMA else fields)
    for sec, fields in SCHEMA.items()
}

SPY_SCHEMA: Dict[str, Any] = {
    "maker": {"instance": str, "market": str, "ledger": str},
    "capital": {"side_usd": float, "base_usd": float},
    "quote": {"size_usd": float, "pos_cap_usd": float, "t_stale_book_sec": float},
    "lifecycle": {"t_min_rest_sec": float, "min_reprice_bps": float, "n_reject": int,
                  "t_backoff_sec": float, "qty_tol": float, "unknown_window_sec": float},
    "core": {"reconcile_sec": float, "reconcile_tol": float, "reconcile_tol_hedge": float,
             "passive_multiplier": float, "hedge_multiplier": float},
    "risk": {"t_cool_sec": float, "arcus_push_gap_sec": float, "hedge_push_gap_sec": float,
             "n_err": int, "unhedged_alarm_usd": float, "t_hedge_timeout_sec": float,
             "vol_1m_bps": float, "vol_cool_sec": float, "basis_dev_bps": float,
             "basis_window_sec": float, "basis_cool_sec": float, "margin_l2": float,
             "t_force_sec": float, "daily_loss_limit_usd": float, "campaign_loss_limit_usd": float,
             "max_opening_wear_usd": float, "max_batch_hold_sec": float,
             "unattributed_loss_usd": float},
    # where each sampled value came from and the sampling window it rests on
    "provenance": {"source": str, **{k: str for k in SAMPLED_PARAMS}},
    # boost-window sessions; opening stays closed until verified with a source
    "boost_window": {"verified": bool, "source": str, "verified_at": str, "sessions": list},
    # corporate-action gate (decision 12): calendar freshness, exchange holidays, reviewed events
    "corporate": {"refresh_sec": float, "max_age_sec": float, "market_holidays": list,
                  "reviewed_action_ids": list},
    "loss": {"arcus_maker_fee_bps": float, "arcus_exit_bps": float, "hedge_exit_bps": float},
    "rate_limit": {"arcus_per_sec": float, "rh_per_sec": float, "pause_sec": float},
    "sim": {"qty_step": float, "min_qty": float, "min_notional_usd": float, "price_tick": float},
    "hedge": {"market": str, "slip_bps": float, "push_confirm_sec": float,
              "unknown_settle_sec": float, "unwind_slip_bps": float},
    "sim_hedge": {"qty_step": float, "min_qty": float, "min_notional_usd": float,
                  "price_tick": float},
    "replay": {"depth_csv": str, "trades_csv": str},
}

SPY_CAPITAL_SCALED = (("quote", "size_usd"), ("quote", "pos_cap_usd"), ("risk", "unhedged_alarm_usd"),
                      ("risk", "daily_loss_limit_usd"), ("risk", "campaign_loss_limit_usd"),
                      ("risk", "max_opening_wear_usd"), ("risk", "unattributed_loss_usd"))


def _require(node: Dict[str, Any], schema: Dict[str, Any], path: str = "") -> None:
    for key, want in schema.items():
        here = f"{path}.{key}" if path else key
        if key not in node:
            raise ConfigError(f"missing config key '{here}'")
        if isinstance(want, dict):
            _require(node[key], want, here)


def _apply_capital_and_paths(
    raw: Dict[str, Any],
    path: str,
    scaled_keys: Tuple[Tuple[str, str], ...],
    path_keys: Tuple[Tuple[str, str], ...],
) -> Tuple[Dict[str, Any], str]:
    cap = raw["capital"]
    if not all(math.isfinite(v) and v > 0 for v in (cap["side_usd"], cap["base_usd"])):
        raise ConfigError(f"capital.side_usd and capital.base_usd must be finite and > 0, got {cap!r}")
    scale = cap["side_usd"] / cap["base_usd"]
    for section, key in scaled_keys:
        raw[section][key] = raw[section][key] * scale
    # 2x leaves room for flooring size/px to qty_step, which can drop a quote below the minimum.
    # shortcut: checks the sim minimums with no price; add a runner preflight against live
    # MarketMeta (min_notional, hedge min_qty * px) if a live minimum ever exceeds the sim one.
    floor = 2 * max(raw["sim"]["min_notional_usd"], raw["sim_hedge"]["min_notional_usd"])
    if raw["quote"]["size_usd"] < floor:
        raise ConfigError(f"quote.size_usd scaled to {raw['quote']['size_usd']:g} by capital is "
                          f"below 2x the venue min_notional_usd ({floor:g})")
    digest = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
    cfg_dir = os.path.dirname(os.path.abspath(path))
    for section, key in path_keys:
        if raw[section][key] != ":memory:":
            raw[section][key] = _resolve_data_path(raw[section][key], cfg_dir)
    return raw, digest


def load_maker_config(path: str) -> Tuple[Dict[str, Any], str]:
    """Return (config, sha256 of its canonical JSON) for run metadata.

    Relative data paths resolve against the config file's directory, not the cwd.
    """
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    _validate(raw, FULL_SCHEMA)
    _require(raw, SCHEMA)
    for sec, defaults in OPTIONAL_DEFAULTS.items():
        for key, default in defaults.items():
            raw[sec].setdefault(key, default)
    q = raw["quote"]
    if not 0 <= q["guard_cancel_bps"] <= q["guard_place_bps"]:
        raise ConfigError("quote.guard_place_bps must be >= guard_cancel_bps >= 0 (the gap is "
                          "the hysteresis that stops place/cancel loops)")
    if q["fair_source"] not in ("mid", "microprice"):
        raise ConfigError(f"quote.fair_source must be 'mid' or 'microprice', got {q['fair_source']!r}")
    if not (math.isfinite(q["skew_bps"]) and q["skew_bps"] >= 0.0):
        raise ConfigError(f"quote.skew_bps must be finite and >= 0, got {q['skew_bps']!r}")
    h = raw["hedge"]
    if h["proxy"] and not h["proxy"].startswith(("http://", "https://", "socks5://", "socks5h://")):
        raise ConfigError(f"hedge.proxy must be empty or a proxy URL, got {h['proxy']!r}")
    if not (math.isfinite(h["band_usd"]) and h["band_usd"] >= 0.0):
        raise ConfigError(f"hedge.band_usd must be finite and >= 0, got {h['band_usd']!r}")
    rl = raw["rate_limit"]
    rl.setdefault("lighter_burst", max(1.0, rl["lighter_per_sec"]))  # old behaviour: one second's worth
    if not (math.isfinite(rl["lighter_burst"]) and rl["lighter_burst"] >= 1.0):
        raise ConfigError(f"rate_limit.lighter_burst must be finite and >= 1, got {rl['lighter_burst']!r}")
    w = raw["window"]
    for key in ("eligible_markets", "holidays"):  # dates must be quoted strings, not YAML dates
        if not isinstance(w[key], list) or not all(isinstance(v, str) for v in w[key]):
            raise ConfigError(f"'window.{key}' must be a list of strings, got {w[key]!r}")
    try:
        deadline = parse_hhmm(w["t_unwind_deadline_et"])
    except (TypeError, ValueError):
        deadline = None
    if deadline is None or not CASH_OPEN < deadline < CASH_CLOSE:
        raise ConfigError(f"window.t_unwind_deadline_et must be HH:MM between {CASH_OPEN:%H:%M} "
                          f"and {CASH_CLOSE:%H:%M} ET, got {w['t_unwind_deadline_et']!r}")
    if w["t_end_buffer_sec"] <= CHECK_BEFORE_SWITCH_SEC:
        raise ConfigError("window.t_end_buffer_sec must close before the Sunday check "
                          f"(> {CHECK_BEFORE_SWITCH_SEC})")
    cfg, digest = _apply_capital_and_paths(
        raw, path, CAPITAL_SCALED,
        (("maker", "ledger"), ("replay", "depth_csv"), ("replay", "trades_csv"),
         ("replay", "hedge_book_csv"), ("replay", "schedule_json")),
    )
    if cfg["hedge"]["band_usd"] > 0 and cfg["hedge"]["band_usd"] >= cfg["risk"]["unhedged_alarm_usd"]:
        raise ConfigError(f"hedge.band_usd ({cfg['hedge']['band_usd']:g}) must be < "
                          f"risk.unhedged_alarm_usd ({cfg['risk']['unhedged_alarm_usd']:g})")
    return cfg, digest


def load_spy_config(path: str) -> Tuple[Dict[str, Any], str]:
    """Load and validate a strict SPY maker config, scaling USD keys by capital."""
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    _validate(raw, SPY_SCHEMA)
    _require(raw, SPY_SCHEMA)
    for k in SAMPLED_PARAMS:
        sec = "lifecycle" if k in raw["lifecycle"] else "risk"
        if not (math.isfinite(raw[sec][k]) and raw[sec][k] > 0):
            raise ConfigError(f"{sec}.{k} must be finite and > 0 (sampled; empty blocks opening)")
    for k, v in raw["provenance"].items():
        if not v.strip():
            raise ConfigError(f"provenance.{k} must record its source / sampling window")
    _check_boost_window(raw["boost_window"])
    _check_corporate(raw["corporate"])
    if raw["hedge"]["unknown_settle_sec"] <= 0 or not math.isfinite(raw["hedge"]["unknown_settle_sec"]):
        raise ConfigError("hedge.unknown_settle_sec must be positive")
    rl = raw["rate_limit"]
    if not all(math.isfinite(rl[k]) and rl[k] > 0 for k in ("arcus_per_sec", "rh_per_sec")):
        raise ConfigError("rate_limit.arcus_per_sec and rate_limit.rh_per_sec must be finite and > 0")
    if not math.isfinite(rl["pause_sec"]) or rl["pause_sec"] < 0:
        raise ConfigError("rate_limit.pause_sec must be finite and >= 0")
    return _apply_capital_and_paths(
        raw, path, SPY_CAPITAL_SCALED,
        (("maker", "ledger"), ("replay", "depth_csv"), ("replay", "trades_csv")),
    )


_SESSION_KEYS = {"tz", "start", "end", "weekdays", "holidays"}


def _session(raw: Any) -> BoostSession:
    if not isinstance(raw, dict) or set(raw) != _SESSION_KEYS:
        raise ConfigError(f"boost_window session needs exactly {sorted(_SESSION_KEYS)}, got {raw!r}")
    days, hols = raw["weekdays"], raw["holidays"]
    if not isinstance(days, list) or not days or not all(
            isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6 for d in days):
        raise ConfigError(f"boost_window weekdays must be a non-empty list of ints 0-6, got {days!r}")
    if not isinstance(hols, list) or not all(isinstance(h, str) for h in hols):
        raise ConfigError(f"boost_window holidays must be quoted date strings, got {hols!r}")
    try:
        ZoneInfo(raw["tz"])
        for h in hols:
            dt.date.fromisoformat(h)  # contains() matches isoformat; anything else never would
        parse_hhmm(raw["start"])
        if raw["end"] != "24:00":
            parse_hhmm(raw["end"])
    except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
        raise ConfigError(f"bad boost_window session {raw!r}: {exc}") from exc
    if raw["start"] == raw["end"]:  # contains() would read it as open all day
        raise ConfigError(f"boost_window session start == end: {raw!r}")
    return BoostSession(raw["tz"], raw["start"], raw["end"], frozenset(days), frozenset(hols))


def _check_boost_window(w: Dict[str, Any]) -> None:
    if not isinstance(w["sessions"], list):
        raise ConfigError(f"boost_window.sessions must be a list, got {w['sessions']!r}")
    sessions = [_session(s) for s in w["sessions"]]
    if w["verified"] and not (w["source"].strip() and w["verified_at"].strip() and sessions):
        raise ConfigError("boost_window.verified needs source, verified_at and at least one session")


def spy_boost_window(cfg: Dict[str, Any]) -> BoostWindow:
    """The configured boost window; closed for opening unless verified."""
    w = cfg["boost_window"]
    return BoostWindow(tuple(_session(s) for s in w["sessions"]), verified=w["verified"])


def _check_corporate(c: Dict[str, Any]) -> None:
    if not (math.isfinite(c["refresh_sec"]) and c["refresh_sec"] > 0
            and math.isfinite(c["max_age_sec"]) and c["max_age_sec"] > c["refresh_sec"]):
        raise ConfigError("corporate: need 0 < refresh_sec < max_age_sec (finite)")
    for key in ("market_holidays", "reviewed_action_ids"):
        if not isinstance(c[key], list) or not all(isinstance(v, str) and v.strip() for v in c[key]):
            raise ConfigError(f"corporate.{key} must be a list of quoted strings, got {c[key]!r}")
    try:
        for h in c["market_holidays"]:
            dt.date.fromisoformat(h)
    except ValueError as exc:
        raise ConfigError(f"corporate.market_holidays: {exc}") from exc


def spy_corporate_watch(cfg: Dict[str, Any], fetch_actions: Any, fetch_rh_status: Any) -> CorporateWatch:
    """The corporate-action gate for the live Arcus / RH adapters' read-only calls."""
    c = cfg["corporate"]
    return CorporateWatch(fetch_actions, fetch_rh_status, market=cfg["maker"]["market"],
                          holidays=frozenset(c["market_holidays"]),
                          reviewed_ids=frozenset(c["reviewed_action_ids"]),
                          refresh_sec=c["refresh_sec"], max_age_sec=c["max_age_sec"])
