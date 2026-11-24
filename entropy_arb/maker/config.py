"""Maker config: strict YAML schema, every key required (no silent defaults)."""
from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Any, Dict, Tuple

import yaml

from entropy_arb.config import ConfigError, _resolve_data_path, _validate
from entropy_arb.maker.window import CASH_CLOSE, CASH_OPEN, CHECK_BEFORE_SWITCH_SEC, parse_hhmm

SCHEMA: Dict[str, Any] = {
    "maker": {"instance": str, "market": str, "ledger": str},
    # side_usd = capital per venue; the USD amounts below are written for base_usd
    "capital": {"side_usd": float, "base_usd": float},
    "quote": {"size_usd": float, "pos_cap_usd": float, "d_target_bps": float, "d_cap_bps": float,
              "d_min_bps": float, "d_max_bps": float, "ahead_depth_min_usd": float,
              "t_stale_book_sec": float},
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
    "hedge": {"market": str, "slip_bps": float, "push_confirm_sec": float,
              "unwind_slip_bps": float},
    "sim_hedge": {"qty_step": float, "min_qty": float, "min_notional_usd": float,
                  "price_tick": float, "top_notional_usd": float},
    "window": {"start_offset_sec": float, "t_end_buffer_sec": float, "min_weekly_budget_usd": float,
               "eligible_markets": list, "eligible_count": int, "holidays": list,
               "t_unwind_deadline_et": str},
    "replay": {"depth_csv": str, "trades_csv": str, "hedge_book_csv": str, "schedule_json": str},
}

# Amounts that scale with our capital; bps, seconds, ratios and market-side USD
# (ahead depth, incentive budget, sim book) do not.
CAPITAL_SCALED = (("quote", "size_usd"), ("quote", "pos_cap_usd"), ("risk", "unhedged_alarm_usd"),
                  ("risk", "weekly_loss_usd"), ("risk", "total_loss_usd"))


def _require(node: Dict[str, Any], schema: Dict[str, Any], path: str = "") -> None:
    for key, want in schema.items():
        here = f"{path}.{key}" if path else key
        if key not in node:
            raise ConfigError(f"missing config key '{here}'")
        if isinstance(want, dict):
            _require(node[key], want, here)


def load_maker_config(path: str) -> Tuple[Dict[str, Any], str]:
    """Return (config, sha256 of its canonical JSON) for run metadata.

    Relative data paths resolve against the config file's directory, not the cwd.
    """
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    _validate(raw, SCHEMA)
    _require(raw, SCHEMA)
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
    cap = raw["capital"]
    if not all(math.isfinite(v) and v > 0 for v in (cap["side_usd"], cap["base_usd"])):
        raise ConfigError(f"capital.side_usd and capital.base_usd must be finite and > 0, got {cap!r}")
    scale = cap["side_usd"] / cap["base_usd"]
    for section, key in CAPITAL_SCALED:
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
    for section, key in (("maker", "ledger"), ("replay", "depth_csv"), ("replay", "trades_csv"),
                         ("replay", "hedge_book_csv"), ("replay", "schedule_json")):
        if raw[section][key] != ":memory:":
            raw[section][key] = _resolve_data_path(raw[section][key], cfg_dir)
    return raw, digest
