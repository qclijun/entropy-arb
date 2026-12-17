#!/usr/bin/env python3
"""Dividend scanner monitor (ticket 06): thin read-only CLI over the
ticket 01-05 library (`evaluate` / `AlertTracker` / recording plan).

    .venv/bin/python tools/xdividend.py --once --out logs/xdividend
    .venv/bin/python tools/xdividend.py --duration 3600 --out logs/xdividend \
        --venues hl,binance --symbols EWY

Each tick builds a DividendView (live: discovered hl+binance books via the
venues feeds, Arcus calendar poller, predicted funding per in-scope
market via the dividend_sources adapters -> PairScenario funding points,
unknown_leg_rule per in-scope event; in tests: an injected provider),
runs evaluate+alerts at the configured
cadence, appends one JSON record to <out>/dividend.jsonl, prints the
human summary + any new alert transitions to stdout, refreshes
<out>/symbols.txt from the recording plan (xcollect --symbols format;
start a SEPARATE xcollect with its own --out against it — this tool never
touches an existing recording tree or any service), and persists the
alert state to <out>/state.json. Corrupt state restarts confirmation
from scratch with a visible warning instead of crashing.

Read-only boundary (spec §1): this module imports no order/execution
path, sends nothing, and writes only under --out. Live admissions, clocks,
fees and exit evidence are not configured by default, so live scores stay
UNKNOWN/degraded with reasons visible rather than fabricated; leg rules
are explicit UNKNOWN and funding UNKNOWNs ride scenario source_refs.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entropy_arb.cross.dividend import (  # noqa: E402
    AlertTracker,
    AlertTransition,
    DividendView,
    EvaluationResult,
    PairScenario,
    evaluate_with_alerts,
    format_human_summary,
    make_key_state,
)
from entropy_arb.cross.dividend_events import DividendConfig  # noqa: E402
from entropy_arb.cross.dividend_evidence import (  # noqa: E402
    apply_evidence_inputs,
    input_sources_health,
    load_evidence_pack,
    load_fee_profile,
    load_security_master,
)
from entropy_arb.cross.dividend_metadata import (  # noqa: E402
    admission_evidence_from_spec,
    fetch_arcus_corporate_actions,
    fetch_arcus_markets,
    fetch_binance_exchange_info,
    margin_pressure_input_from_spec,
    parse_arcus_market,
    parse_binance_exchange_info,
    parse_hl_meta_and_asset_ctxs,
    unknown_contract_spec,
)
from entropy_arb.cross.dividend_recording import (  # noqa: E402
    RecordingConfig,
    build_recording_plan,
    first_path_required_market_ids,
    recording_plan_symbols_text,
)
from entropy_arb.cross.dividend_sources import (  # noqa: E402
    CalendarPoller,
    PredictedFunding,
    binance_predicted_funding,
    fetch_binance_premium_index,
    fetch_hl_meta_and_asset_ctxs,
    fetch_hl_predicted_fundings,
    funding_point_from_predicted,
    hl_ctx_predicted_funding,
    hl_predicted_funding,
    leg_quote_from_snapshot,
    parse_arcus_actions,
    provenance_fast_levels,
    unknown_leg_rule,
)

ViewProvider = Callable[[int, int], DividendView]

STATE_NAME = "state.json"
JSONL_NAME = "dividend.jsonl"
SYMBOLS_NAME = "symbols.txt"


def parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Read-only dividend-arbitrage monitor (no orders, ever).")
    p.add_argument("--once", action="store_true",
                   help="single evaluation tick, then exit")
    p.add_argument("--duration", type=float, default=None,
                   help="stop after this many seconds (loop mode)")
    p.add_argument("--out", default="logs/xdividend",
                   help="output directory for JSONL/state/symbols (default: %(default)s)")
    p.add_argument("--venues", default="hl,binance",
                   help="explicit discovery venues, comma list (default: %(default)s)")
    p.add_argument("--symbols", default="",
                   help="comma list of canonical symbols to watch (default: all discovered)")
    p.add_argument("--cadence", type=int, default=None,
                   help="seconds between ticks (default: DividendConfig.alert_cadence_sec)")
    p.add_argument("--confirm-samples", type=int, default=None,
                   help="consecutive valid samples to upgrade an alert")
    p.add_argument("--safety-margin", type=int, default=None,
                   help="seconds subtracted from the original deadline")
    p.add_argument("--min-base-yield", type=float, default=None,
                   help="minimum base round-trip yield to upgrade")
    p.add_argument("--tiers", default=None,
                   help="comma list of scan tier notionals in USD")
    p.add_argument("--source-poll-sec", type=int, default=None,
                   help="calendar source poll gap after success (default: DividendConfig.source_poll_sec)")
    p.add_argument("--source-backoff-base-sec", type=int, default=None,
                   help="first failure retry backoff (default: DividendConfig.source_backoff_base_sec)")
    p.add_argument("--source-backoff-max-sec", type=int, default=None,
                   help="maximum failure retry backoff (default: DividendConfig.source_backoff_max_sec)")
    p.add_argument("--source-max-age-sec", type=int, default=None,
                   help="cached source evidence expiry (default: DividendConfig.source_max_age_sec)")
    p.add_argument("--pre-record-sec", type=int, default=None,
                   help="recording lead before an event instant (default: RecordingConfig.pre_record_sec)")
    p.add_argument("--unlock-timeout-sec", type=int, default=None,
                   help="recording unlock timeout (default: RecordingConfig.unlock_timeout_sec)")
    p.add_argument("--security-master", default=None,
                   help="security_master.yaml path (identity evidence; missing fields stay UNKNOWN)")
    p.add_argument("--fee-profile", default=None,
                   help="fee_profile.yaml path (per-venue taker/maker bps + discount)")
    p.add_argument("--evidence-dir", default=None,
                   help="human-verified evidence pack directory (events/leg_rules/clocks/exits/special_funding)")
    return p.parse_args(argv)


def build_config(ns: argparse.Namespace) -> DividendConfig:
    """CLI args -> DividendConfig; absent args keep the dataclass defaults."""
    cfg = DividendConfig()
    changes: dict[str, Any] = {}
    if ns.cadence is not None:
        changes["alert_cadence_sec"] = ns.cadence
    if ns.confirm_samples is not None:
        changes["alert_confirm_samples"] = ns.confirm_samples
    if ns.safety_margin is not None:
        changes["safety_margin_sec"] = ns.safety_margin
    if ns.min_base_yield is not None:
        changes["min_base_yield"] = ns.min_base_yield
    if ns.tiers:
        changes["scan_tiers_usd"] = tuple(
            float(t) for t in ns.tiers.split(",") if t.strip())
    if ns.source_poll_sec is not None:
        changes["source_poll_sec"] = ns.source_poll_sec
    if ns.source_backoff_base_sec is not None:
        changes["source_backoff_base_sec"] = ns.source_backoff_base_sec
    if ns.source_backoff_max_sec is not None:
        changes["source_backoff_max_sec"] = ns.source_backoff_max_sec
    if ns.source_max_age_sec is not None:
        changes["source_max_age_sec"] = ns.source_max_age_sec
    if changes:
        cfg = dataclasses.replace(cfg, **changes)
    return cfg


def build_recording_config(ns: argparse.Namespace) -> RecordingConfig:
    """CLI args -> RecordingConfig; absent args keep the dataclass defaults."""
    rcfg = RecordingConfig()
    changes: dict[str, Any] = {}
    if ns.pre_record_sec is not None:
        changes["pre_record_sec"] = ns.pre_record_sec
    if ns.unlock_timeout_sec is not None:
        changes["unlock_timeout_sec"] = ns.unlock_timeout_sec
    if changes:
        rcfg = dataclasses.replace(rcfg, **changes)
    return rcfg


def startup_lines(ns: argparse.Namespace, cfg: DividendConfig) -> list:
    rcfg = build_recording_config(ns)
    return [
        f"config_version={cfg.version}",
        f"config alert_cadence_sec={cfg.alert_cadence_sec} "
        f"alert_confirm_samples={cfg.alert_confirm_samples} "
        f"safety_margin_sec={cfg.safety_margin_sec} "
        f"min_base_yield={cfg.min_base_yield} tiers_usd={list(cfg.scan_tiers_usd)} "
        f"source_poll_sec={cfg.source_poll_sec} "
        f"source_backoff_base_sec={cfg.source_backoff_base_sec} "
        f"source_backoff_max_sec={cfg.source_backoff_max_sec} "
        f"source_max_age_sec={cfg.source_max_age_sec} "
        f"recording_pre_record_sec={rcfg.pre_record_sec} "
        f"recording_unlock_timeout_sec={rcfg.unlock_timeout_sec} "
        f"recording_config_version={rcfg.version}",
        f"inputs evidence_dir={ns.evidence_dir} security_master={ns.security_master} "
        f"fee_profile={ns.fee_profile}",
        f"mode={'once' if ns.once else 'loop'} duration={ns.duration} "
        f"out={ns.out} venues={ns.venues} symbols={ns.symbols or 'ALL'}",
        "sources live_admissions/clocks/fees/exit_evidence=UNCONFIGURED "
        "(UNKNOWN by design; leg rules UNKNOWN, predicted funding via "
        "dividend_sources adapters - see honesty notes)",
    ]


# --- alert state persistence ----------------------------------------------------

def _key_to_json(key: tuple) -> list:
    return [str(key[0]), str(key[1]), str(key[2]), str(key[3]), float(key[4])]


def _state_to_json(state: Any) -> dict:
    entries = []
    for key, st in state.entries:
        entries.append([
            _key_to_json(key),
            {
                "count": st.count,
                "last_valid_ts": st.last_valid_ts,
                "last_seqs": list(st.last_seqs) if st.last_seqs is not None else None,
                "fingerprint": (
                    [list(st.fingerprint[0]), st.fingerprint[1]]
                    if st.fingerprint is not None else None),
                "alerted_final": st.alerted_final,
                "alerted_estimate": st.alerted_estimate,
            },
        ])
    return {"config_version": None, "entries": entries,
            "seen_evals": [list(s) for s in state.seen_evals]}


def _state_from_json(data: Any) -> Any:
    from entropy_arb.cross.dividend import AlertState  # noqa: PLC0415
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list) \
            or not isinstance(data.get("seen_evals"), list):
        raise ValueError("state shape invalid")
    entries = []
    for key_raw, st_raw in data["entries"]:
        if not isinstance(st_raw, dict):
            raise ValueError("state entry invalid")
        key = (str(key_raw[0]), str(key_raw[1]), str(key_raw[2]),
               str(key_raw[3]), float(key_raw[4]))
        fp = st_raw.get("fingerprint")
        fingerprint = (tuple(int(x) for x in fp[0]), fp[1]) if fp else None
        last_seqs = st_raw.get("last_seqs")
        entries.append((key, make_key_state(
            count=int(st_raw["count"]),
            last_valid_ts=st_raw["last_valid_ts"],
            last_seqs=(tuple(int(x) for x in last_seqs[:2])  # type: ignore[arg-type]
                       if last_seqs and len(last_seqs) == 2 else None),
            fingerprint=fingerprint,
            alerted_final=bool(st_raw["alerted_final"]),
            alerted_estimate=bool(st_raw["alerted_estimate"]),
        )))
    seen = tuple((int(ts), int(seq)) for ts, seq in data["seen_evals"])
    return AlertState(entries=tuple(entries), seen_evals=seen)


def save_state(out_dir: Path, tracker: AlertTracker, cfg: DividendConfig) -> None:
    payload = _state_to_json(tracker.snapshot())
    payload["config_version"] = cfg.version
    (out_dir / STATE_NAME).write_text(json.dumps(payload, sort_keys=True) + "\n")


def load_tracker(out_dir: Path, cfg: DividendConfig, log: Callable[[str], None]) -> AlertTracker:
    """Restore continuity from state.json; corrupt/config-changed -> fresh."""
    path = out_dir / STATE_NAME
    if not path.exists():
        return AlertTracker(cfg)
    try:
        raw = json.loads(path.read_text())
    except Exception as exc:  # corrupt/foreign state must never crash the monitor
        log(f"WARN state_corrupt_restart_from_scratch path={path} error={exc!r} "
            "(alert continuity re-confirms from zero samples)")
        return AlertTracker(cfg)
    # Continuity evidence recorded under a different config must not carry
    # silently across the change (spec \u00a76): fresh tracker, visible warning.
    stored_version = raw.get("config_version") if isinstance(raw, dict) else None
    if stored_version != cfg.version:
        log(f"WARN state_config_mismatch_restart_from_scratch path={path} "
            f"stored_config_version={stored_version!r} current_config_version={cfg.version} "
            "(alert continuity re-confirms from zero samples)")
        return AlertTracker(cfg)
    try:
        state = _state_from_json(raw)
    except Exception as exc:  # corrupt/foreign state must never crash the monitor
        log(f"WARN state_corrupt_restart_from_scratch path={path} error={exc!r} "
            "(alert continuity re-confirms from zero samples)")
        return AlertTracker(cfg)
    return AlertTracker.from_snapshot(state, cfg)


# --- per-tick output ----------------------------------------------------------------

def result_record(result: EvaluationResult, cfg: DividendConfig,
                  extra: Optional[dict] = None) -> dict:
    rec: dict[str, Any] = {
        "evaluated_ts": result.evaluated_ts,
        "cursor_seq": result.cursor_seq,
        "config_version": result.config_version,
        "config_digest": cfg.digest(),
        "health": {
            "status": result.health.status,
            "reasons": list(result.health.reasons),
            "missing_market_ids": list(result.health.missing_market_ids),
            "degraded_score_count": result.health.degraded_score_count,
            "gaps": [dataclasses.asdict(g) for g in result.health.coverage_gaps],
        },
        "events": [{
            "event_id": e.event_id, "security_id": e.security_id,
            "status": e.status, "revision_id": e.revision_id,
            "evidence_level": e.evidence_level, "reasons": list(e.reasons),
        } for e in result.events],
        "scores": [{
            "event_id": s.event_id, "revision_id": s.revision_id,
            "security_id": s.security_id,
            "long_market_id": s.long_market_id,
            "short_market_id": s.short_market_id,
            "tier_usd": s.tier_usd, "stage": s.stage,
            "evidence_level": s.evidence_level,
            "eligible": s.eligible_for_continuity,
            "estimate_eligible": s.estimate_eligible,
            "degraded": s.degraded,
            "base_yield": s.base_yield, "stress_yield": s.stress_yield,
            "stress_per_share": s.stress_per_share,
            "seconds_left": s.seconds_left,
            "regular_funding_net": (
                s.breakdown.regular_funding_net if s.breakdown else None),
            "reasons": list(s.reasons),
        } for s in result.scores],
        "transitions": [dataclasses.asdict(t) for t in result.alerts],
    }
    if extra:
        rec["sources"] = extra
    return rec


def emit_tick(now_ts: int, view: DividendView, cfg: DividendConfig,
              tracker: AlertTracker, out_dir: Path,
              log: Callable[[str], None] = print,
              extra: Optional[dict] = None) -> EvaluationResult:
    result = evaluate_with_alerts(now_ts, view, cfg, tracker)
    if view.unapplied_evidence:
        merged: dict[str, Any] = dict(extra) if extra else {}
        ep = dict(merged.get("evidence_pack") or {})
        ep["unapplied"] = list(dict.fromkeys(
            list(ep.get("unapplied") or []) + list(view.unapplied_evidence)))
        merged["evidence_pack"] = ep
        extra = merged
        for reason in view.unapplied_evidence:
            log(f"WARN evidence_unapplied {reason}")
    record = result_record(result, cfg, extra=extra)
    with open(out_dir / JSONL_NAME, "a") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    log(format_human_summary(result).rstrip("\n"))
    for t in result.alerts:
        log(f"ALERT {t.kind} {t.event_id} rev={t.revision_id} "
            f"long={t.long_market_id} short={t.short_market_id} "
            f"tier_usd={t.tier_usd:g} ts={t.ts} "
            f"consecutive_valid={t.consecutive_valid}")
    if result.recording_plan is not None:
        (out_dir / SYMBOLS_NAME).write_text(
            recording_plan_symbols_text(result.recording_plan))
    save_state(out_dir, tracker, cfg)
    return result


def duration_reached(start: float, now: float, duration: Optional[float],
                     cadence_sec: float) -> bool:
    """Shared --duration guard for both loops: stop once elapsed reaches the
    limit, or when the next tick would start at/after it (never sleep into
    a tick past the limit)."""
    if duration is None:
        return False
    elapsed = now - start
    return elapsed >= duration or elapsed + cadence_sec >= duration


def run_loop(provider: ViewProvider, cfg: DividendConfig, tracker: AlertTracker,
             out_dir: Path, *, once: bool, duration: Optional[float],
             now_fn: Callable[[], float], sleep_fn: Callable[[float], None],
             log: Callable[[str], None] = print,
             extra: Optional[dict] = None) -> int:
    """Sync tick loop (tests inject provider/clock; live uses the async twin)."""
    start = now_fn()
    tick = 0
    while True:
        now_ts = int(now_fn())
        emit_tick(now_ts, provider(now_ts, tick), cfg, tracker, out_dir, log=log,
                  extra=extra)
        tick += 1
        if once:
            break
        if duration_reached(start, now_fn(), duration, cfg.alert_cadence_sec):
            break
        sleep_fn(float(cfg.alert_cadence_sec))
    return 0


# --- live provider: explicit venues, feed snapshots, Arcus calendar -------------------

# --- live tick builder: one testable seam for _live_main and the tests ------

def required_markets_for(markets: Any, scoped_symbols: Optional[Any] = None) -> tuple:
    """Required first-path markets for the in-scope bases.

    With no explicit scope (--symbols empty, the default live path) the
    bases come from discovery itself, so missing legs are reported on the
    default run too instead of only when the operator scoped symbols.
    """
    bases = ({str(s).upper() for s in scoped_symbols} if scoped_symbols
             else {m.base.upper() for m in markets})
    required: set = set()
    for base in bases:
        required.update(first_path_required_market_ids(base))
    return tuple(sorted(required))


def _unknown_predicted(source_ref: str, reason: str) -> PredictedFunding:
    return PredictedFunding(rate=None, mark_price=None, settlement_ts=None,
                            source_ref=source_ref,
                            reasons=(f"UNKNOWN:{reason}",))


def build_live_view(*, now_ts: int, markets: Any, quotes: Any, revisions: Any,
                    next_seq_box: list,
                    binance_premium_fetcher: Optional[Callable] = None,
                    hl_predicted_fetcher: Optional[Callable] = None,
                    hl_ctx_fetcher: Optional[Callable] = None,
                    binance_exchange_info_fetcher: Optional[Callable] = None,
                    arcus_markets_fetcher: Optional[Callable] = None,
                    recording_cfg: Optional[RecordingConfig] = None,
                    recording_requests: Any = (),
                    scoped_symbols: Optional[Any] = None,
                    admissions: Any = (), clocks: Any = (),
                    reference_prices: Optional[dict] = None,
                    ) -> tuple:
    """Build one live DividendView from discovered markets + injected fetchers.

    Per in-scope market the predicted funding is fetched through the
    dividend_sources adapters (Binance premiumIndex; HL predictedFundings
    with HL ctxs fallback, builder-dex absence staying UNKNOWN with its
    reason preserved) and turned into FundingPoints on each ordered pair's
    PairScenario. Every in-scope event gets an explicit unknown_leg_rule
    per market: live rules are UNKNOWN by design until a verified
    announcement shape exists, never silently FULL/EXPLICIT_NONE.
    Returns (view, sources) where sources records every fetch outcome
    (rate/settlement/reasons) for the JSONL tick record. Fees, exit
    evidence and the rest of each scenario stay UNKNOWN (None).
    Machine metadata fetchers (exchangeInfo / HL metaAndAssetCtxs / Arcus
    markets) populate admissions when no explicit `admissions` are passed;
    security-master identity and fee profile are overlaid later by
    `apply_evidence_inputs` (ticket 07).
    """
    markets = list(markets)
    discovered = tuple(sorted(m.id for m in markets))
    required = required_markets_for(markets, scoped_symbols)
    plan = build_recording_plan(tuple(recording_requests),
                                discovered_market_ids=discovered,
                                required_market_ids=required,
                                now_ts=now_ts, cfg=recording_cfg)
    sources: dict[str, Any] = {
        "required_market_ids": list(required),
        "missing_market_ids": list(plan.missing_market_ids),
    }
    raw_cache: dict[tuple, tuple[bool, Any]] = {}

    def cached_fetch(key: tuple, fn: Optional[Callable], *args: Any) -> Any:
        if key not in raw_cache:
            assert fn is not None
            try:
                raw_cache[key] = (True, fn(*args))
            except Exception as exc:  # fetch failure stays visible UNKNOWN
                raw_cache[key] = (False, exc)
        ok, value = raw_cache[key]
        if not ok:
            raise value
        return value

    admissions_list = list(admissions or ())
    metadata_specs: dict[str, Any] = {}
    if not admissions_list:
        for m in markets:
            venue = str(m.venue)
            dex = venue[3:] if venue.startswith("hl-") else ""
            try:
                if venue == "binance":
                    if binance_exchange_info_fetcher is None:
                        spec = unknown_contract_spec(
                            m, "binance_exchange_info_fetcher_unconfigured")
                    else:
                        spec = parse_binance_exchange_info(
                            cached_fetch(("binance_exchange_info",),
                                         binance_exchange_info_fetcher),
                            market=m)
                elif venue == "hl" or venue.startswith("hl-"):
                    if hl_ctx_fetcher is None:
                        spec = unknown_contract_spec(m, "hl_ctx_fetcher_unconfigured")
                    else:
                        spec = parse_hl_meta_and_asset_ctxs(
                            cached_fetch(("hl_ctx", dex), hl_ctx_fetcher, dex),
                            market=m)
                elif venue == "arcus":
                    if arcus_markets_fetcher is None:
                        spec = unknown_contract_spec(
                            m, "arcus_markets_fetcher_unconfigured")
                    else:
                        spec = parse_arcus_market(
                            cached_fetch(("arcus_markets",), arcus_markets_fetcher),
                            market=m)
                else:
                    spec = unknown_contract_spec(m, "metadata_adapter_unsupported_venue")
            except Exception as exc:  # noqa: BLE001 - fetch failure stays visible UNKNOWN
                spec = unknown_contract_spec(
                    m, f"metadata_fetch_error:{type(exc).__name__}:{exc}")
            metadata_specs[m.id] = spec
            admissions_list.append(admission_evidence_from_spec(spec))
            sources[f"metadata:{m.id}"] = {
                "source_ref": spec.source_ref, "listing_ok": spec.listing_ok,
                "qty_step": spec.qty_step, "min_notional": spec.min_notional,
                "economic_multiplier": spec.economic_multiplier,
                "taker_fee_bps": spec.taker_fee_bps,
                "maker_fee_bps": spec.maker_fee_bps,
                "initial_margin_fraction": spec.initial_margin_fraction,
                "maintenance_margin_fraction": spec.maintenance_margin_fraction,
                "reasons": list(spec.reasons),
            }
    pred_cache: dict[str, PredictedFunding] = {}

    def predicted_for(market: Any) -> PredictedFunding:
        if market.id in pred_cache:
            return pred_cache[market.id]
        venue = str(market.venue)
        pred: Optional[PredictedFunding] = None
        attempts: list[str] = []
        try:
            if venue == "binance":
                if binance_premium_fetcher is None:
                    pred = _unknown_predicted(
                        f"binance:{market.id}", "fetcher_unconfigured")
                else:
                    pred = binance_predicted_funding(
                        cached_fetch(("binance_premium", f"{market.base}USDT"),
                                     binance_premium_fetcher, f"{market.base}USDT"))
            elif venue == "hl" or venue.startswith("hl-"):
                dex = venue[3:] if venue.startswith("hl-") else ""
                coin = f"{dex}:{market.base}" if dex else str(market.base)
                pred_main: Optional[PredictedFunding] = None
                pred_ctx: Optional[PredictedFunding] = None
                if hl_predicted_fetcher is not None:
                    pred_main = hl_predicted_funding(
                        cached_fetch(("hl_pred", dex), hl_predicted_fetcher, dex),
                        coin)
                    attempts.extend(pred_main.reasons)
                if pred_main is None or pred_main.rate is None \
                        or pred_main.settlement_ts is None:
                    if hl_ctx_fetcher is not None:
                        pred_ctx = hl_ctx_predicted_funding(
                            cached_fetch(("hl_ctx", dex), hl_ctx_fetcher, dex),
                            coin)
                        attempts.extend(pred_ctx.reasons)
                if pred_main is not None and pred_main.settlement_ts is not None:
                    pred = pred_main
                elif pred_ctx is not None and pred_ctx.rate is not None:
                    pred = pred_ctx
                elif pred_main is not None:
                    pred = pred_main
                elif pred_ctx is not None:
                    pred = pred_ctx
                else:
                    pred = _unknown_predicted(
                        f"hl:{market.id}", "fetcher_unconfigured")
            else:
                pred = _unknown_predicted(
                    f"{venue}:{market.id}", "predicted_funding_unsupported_venue")
        except Exception as exc:  # noqa: BLE001 - fetch failure stays visible UNKNOWN
            pred = _unknown_predicted(f"{venue}:{market.id}",
                                      f"fetch_error:{type(exc).__name__}:{exc}")
        pred_cache[market.id] = pred
        reasons = list(dict.fromkeys(list(pred.reasons) + attempts))
        sources[f"funding:{market.id}"] = {
            "rate": pred.rate, "mark_price": pred.mark_price,
            "settlement_ts": pred.settlement_ts,
            "source_ref": pred.source_ref, "reasons": reasons,
        }
        return pred

    leg_rules: list = []
    scenarios: list = []
    for rev in revisions:
        event_id = rev.event_id
        sec_markets = [m for m in markets
                       if m.base.upper() == rev.security_id.strip().upper()]
        for m in sec_markets:
            next_seq_box[0] += 1
            leg_rules.append(unknown_leg_rule(
                event_id=event_id, venue=str(m.venue), native_id=m.id,
                received_ts=now_ts, received_seq=next_seq_box[0],
                source_ref="live:unknown_leg_rule"))
        for long_m in sec_markets:
            for short_m in sec_markets:
                if long_m.id == short_m.id:
                    continue
                long_pred = predicted_for(long_m)
                short_pred = predicted_for(short_m)
                long_pt = funding_point_from_predicted(
                    long_pred, venue=str(long_m.venue),
                    market_id=long_m.id, side=+1)
                short_pt = funding_point_from_predicted(
                    short_pred, venue=str(short_m.venue),
                    market_id=short_m.id, side=-1)
                long_spec = metadata_specs.get(long_m.id)
                short_spec = metadata_specs.get(short_m.id)
                long_fee_bps = (long_spec.taker_fee_bps
                                if long_spec is not None else None)
                short_fee_bps = (short_spec.taker_fee_bps
                                 if short_spec is not None else None)
                margin_inputs = tuple(
                    margin_pressure_input_from_spec(spec)
                    for spec in (long_spec, short_spec)
                    if spec is not None
                    and (spec.maintenance_margin_fraction is not None
                         or spec.initial_margin_fraction is not None))
                meta_refs = [
                    spec.source_ref for spec in (long_spec, short_spec)
                    if spec is not None
                    and (spec.taker_fee_bps is not None
                         or spec.maintenance_margin_fraction is not None
                         or spec.initial_margin_fraction is not None)]
                next_seq_box[0] += 1
                scenarios.append(PairScenario(
                    event_id=event_id, long_market_id=long_m.id,
                    short_market_id=short_m.id,
                    received_seq=next_seq_box[0],
                    long_funding_points=(long_pt,),
                    short_funding_points=(short_pt,),
                    long_fee_bps=long_fee_bps,
                    short_fee_bps=short_fee_bps,
                    margin_inputs=margin_inputs,
                    source_ref=";".join(dict.fromkeys(
                        [long_pt.source_ref, short_pt.source_ref]
                        + meta_refs))))
    view = DividendView(
        cursor_seq=next_seq_box[0], revisions=tuple(revisions),
        leg_rules=tuple(leg_rules), admissions=tuple(admissions_list),
        clocks=tuple(clocks), quotes=tuple(quotes),
        scenarios=tuple(scenarios),
        reference_prices=reference_prices or {},
        recording_plan=plan)
    return view, sources


async def _live_main(ns: argparse.Namespace, cfg: DividendConfig,
                     tracker: AlertTracker, out_dir: Path, *,
                     evidence_pack: Any = None, security_master: Any = None,
                     fee_profile: Any = None,
                     input_sources: Optional[dict] = None) -> int:
    import aiohttp  # noqa: PLC0415
    from entropy_arb.cross.venues import discover, feeds_for  # noqa: PLC0415

    venues = {v.strip() for v in ns.venues.split(",") if v.strip()}
    symbols = {s.strip().upper() for s in ns.symbols.split(",") if s.strip()}
    async with aiohttp.ClientSession() as session:
        markets = await discover(session, only=venues)
    if symbols:
        markets = [m for m in markets if m.base.upper() in symbols]
    discovered = tuple(sorted(m.id for m in markets))
    required = required_markets_for(markets, symbols or None)
    feeds: Any = feeds_for(markets)
    pollers: dict[str, CalendarPoller] = {}
    for sym in sorted({m.base.upper() for m in markets}):
        market_name = f"{sym}-USD"

        def fetch_arcus(market_name: str = market_name) -> Any:
            return fetch_arcus_corporate_actions(market_name)

        def parse_arcus(body: Any, market_name: str = market_name,
                        sym: str = sym) -> tuple:
            return parse_arcus_actions(
                body, market=market_name, security_id=sym, received_ts=0,
                received_seq=0, source_ref=f"arcus:{market_name}")

        pollers[sym] = CalendarPoller(
            f"arcus:{market_name}", fetch_arcus, parse_arcus,
            min_interval_sec=cfg.source_poll_sec,
            max_age_sec=cfg.source_max_age_sec,
            backoff_base_sec=cfg.source_backoff_base_sec,
            backoff_max_sec=cfg.source_backoff_max_sec)

    next_seq_box = [0]
    recording_cfg = build_recording_config(ns)
    tasks = [asyncio.create_task(f.run()) for f in dict.fromkeys(feeds.values())]
    print(f"live discovered={len(markets)} markets={list(discovered[:8])}"
          f"{'...' if len(discovered) > 8 else ''} required_missing="
          f"{[r for r in required if r not in discovered]}")
    try:
        start = time.time()
        tick = 0
        while True:
            now_ts = int(time.time())
            quotes = []
            for m in markets:
                feed = feeds[m.id]
                snap = feed.snapshot(m, time.time())
                next_seq_box[0] += 1
                q = leg_quote_from_snapshot(
                    m.id, snap, received_seq=next_seq_box[0],
                    received_ts_ms=int(time.time() * 1000),
                    fast_levels=provenance_fast_levels(feed))
                if q is not None:
                    quotes.append(q)
            revisions: tuple = ()
            sources: dict[str, Any] = {}
            for sym, poller in pollers.items():
                polled = poller.refresh(now_ts, next_seq=next_seq_box[0] + 1)
                next_seq_box[0] = polled.next_seq
                revisions = revisions + polled.revisions
                sources[poller.health(now_ts).name] = dataclasses.asdict(
                    poller.health(now_ts))
            if evidence_pack is not None:
                revisions = revisions + evidence_pack.revisions
            view, funding_sources = build_live_view(
                now_ts=now_ts, markets=markets, quotes=quotes,
                revisions=revisions, next_seq_box=next_seq_box,
                binance_premium_fetcher=fetch_binance_premium_index,
                hl_predicted_fetcher=fetch_hl_predicted_fundings,
                hl_ctx_fetcher=fetch_hl_meta_and_asset_ctxs,
                binance_exchange_info_fetcher=fetch_binance_exchange_info,
                arcus_markets_fetcher=fetch_arcus_markets,
                recording_cfg=recording_cfg,
                scoped_symbols=symbols or None)
            view = apply_evidence_inputs(
                view, evidence_pack=evidence_pack,
                security_master=security_master, fee_profile=fee_profile)
            sources.update(funding_sources)
            if input_sources:
                sources.update(input_sources)
            emit_tick(now_ts, view, cfg, tracker, out_dir, extra=sources)
            tick += 1
            if ns.once:
                break
            if duration_reached(start, time.time(), ns.duration,
                                cfg.alert_cadence_sec):
                break
            await asyncio.sleep(float(cfg.alert_cadence_sec))
    finally:
        for task in tasks:
            task.cancel()
    return 0


def _log_input_warnings(sources: dict, log: Callable[[str], None] = print) -> None:
    ep = sources.get("evidence_pack") or {}
    for reason in ep.get("reasons", []):
        log(f"WARN input evidence_pack {reason}")
    for rec in ep.get("rejected", []):
        log(f"WARN evidence_record_rejected kind={rec['kind']} "
            f"path={rec['path']} reasons={rec['reasons']}")
    for key in ("security_master", "fee_profile"):
        for reason in (sources.get(key) or {}).get("reasons", []):
            log(f"WARN input {key} {reason}")


def main(argv: Optional[list] = None, *, provider: Optional[ViewProvider] = None,
         now_fn: Callable[[], float] = time.time,
         sleep_fn: Callable[[float], None] = time.sleep) -> int:
    ns = parse_args(argv)
    cfg = build_config(ns)
    out_dir = Path(ns.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    pack = load_evidence_pack(ns.evidence_dir) if ns.evidence_dir is not None else None
    sm = load_security_master(ns.security_master) if ns.security_master is not None else None
    fp = load_fee_profile(ns.fee_profile) if ns.fee_profile is not None else None
    input_sources = input_sources_health(
        evidence_pack=pack if ns.evidence_dir is not None else None,
        security_master=sm if ns.security_master is not None else None,
        fee_profile=fp if ns.fee_profile is not None else None)
    for line in startup_lines(ns, cfg):
        print(line)
    _log_input_warnings(input_sources)
    tracker = load_tracker(out_dir, cfg, print)
    if provider is not None:
        if pack is not None or sm is not None or fp is not None:
            def merged_provider(now_ts: int, tick: int) -> DividendView:
                return apply_evidence_inputs(
                    provider(now_ts, tick), evidence_pack=pack,
                    security_master=sm, fee_profile=fp)
            return run_loop(merged_provider, cfg, tracker, out_dir, once=ns.once,
                            duration=ns.duration, now_fn=now_fn,
                            sleep_fn=sleep_fn, extra=input_sources or None)
        return run_loop(provider, cfg, tracker, out_dir, once=ns.once,
                        duration=ns.duration, now_fn=now_fn, sleep_fn=sleep_fn)
    return asyncio.run(_live_main(
        ns, cfg, tracker, out_dir, evidence_pack=pack, security_master=sm,
        fee_profile=fp, input_sources=input_sources or None))


if __name__ == "__main__":
    sys.exit(main())
