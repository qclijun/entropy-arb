#!/usr/bin/env python3
"""Dividend scanner monitor (ticket 06): thin read-only CLI over the
ticket 01-05 library (`evaluate` / `AlertTracker` / recording plan).

    .venv/bin/python tools/xdividend.py --once --out logs/xdividend
    .venv/bin/python tools/xdividend.py --duration 3600 --out logs/xdividend \
        --venues hl,binance --symbols EWY

Each tick builds a DividendView (live: discovered hl+binance books via the
venues feeds, Arcus calendar poller, best-effort predicted-funding probes;
in tests: an injected provider), runs evaluate+alerts at the configured
cadence, appends one JSON record to <out>/dividend.jsonl, prints the
human summary + any new alert transitions to stdout, refreshes
<out>/symbols.txt from the recording plan (xcollect --symbols format;
start a SEPARATE xcollect with its own --out against it — this tool never
touches an existing recording tree or any service), and persists the
alert state to <out>/state.json. Corrupt state restarts confirmation
from scratch with a visible warning instead of crashing.

Read-only boundary (spec §1): this module imports no order/execution
path, sends nothing, and writes only under --out. Live admissions, leg
rules and scenarios are not configured by default, so live scores stay
UNKNOWN/degraded with reasons visible rather than fabricated.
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
    evaluate_with_alerts,
    format_human_summary,
)
from entropy_arb.cross.dividend_events import DividendConfig  # noqa: E402
from entropy_arb.cross.dividend_recording import (  # noqa: E402
    build_recording_plan,
    first_path_required_market_ids,
    recording_plan_symbols_text,
)
from entropy_arb.cross.dividend_sources import (  # noqa: E402
    CalendarPoller,
    binance_predicted_funding,
    fetch_binance_premium_index,
    fetch_hl_predicted_fundings,
    hl_predicted_funding,
    leg_quote_from_snapshot,
    parse_arcus_actions,
    provenance_fast_levels,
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
    if changes:
        cfg = dataclasses.replace(cfg, **changes)
    return cfg


def startup_lines(ns: argparse.Namespace, cfg: DividendConfig) -> list:
    return [
        f"config_version={cfg.version}",
        f"config alert_cadence_sec={cfg.alert_cadence_sec} "
        f"alert_confirm_samples={cfg.alert_confirm_samples} "
        f"safety_margin_sec={cfg.safety_margin_sec} "
        f"min_base_yield={cfg.min_base_yield} tiers_usd={list(cfg.scan_tiers_usd)}",
        f"mode={'once' if ns.once else 'loop'} duration={ns.duration} "
        f"out={ns.out} venues={ns.venues} symbols={ns.symbols or 'ALL'}",
        "sources live_admissions/rules/scenarios=UNCONFIGURED "
        "(UNKNOWN by design; see dividend_sources honesty notes)",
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
    from entropy_arb.cross.dividend import AlertState, _KeyState  # noqa: PLC0415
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
        entries.append((key, _KeyState(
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
    """Restore continuity from state.json; corrupt state -> fresh tracker."""
    path = out_dir / STATE_NAME
    if not path.exists():
        return AlertTracker(cfg)
    try:
        state = _state_from_json(json.loads(path.read_text()))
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


def run_loop(provider: ViewProvider, cfg: DividendConfig, tracker: AlertTracker,
             out_dir: Path, *, once: bool, duration: Optional[float],
             now_fn: Callable[[], float], sleep_fn: Callable[[float], None],
             log: Callable[[str], None] = print) -> int:
    """Sync tick loop (tests inject provider/clock; live uses the async twin)."""
    start = now_fn()
    tick = 0
    while True:
        now_ts = int(now_fn())
        emit_tick(now_ts, provider(now_ts, tick), cfg, tracker, out_dir, log=log)
        tick += 1
        if once:
            break
        if duration is not None and now_fn() - start >= duration:
            break
        if duration is not None and now_fn() - start + cfg.alert_cadence_sec >= duration:
            break  # next tick would start at/after the limit; don't sleep into it
        sleep_fn(float(cfg.alert_cadence_sec))
    return 0


# --- live provider: explicit venues, feed snapshots, Arcus calendar -------------------

async def _live_main(ns: argparse.Namespace, cfg: DividendConfig,
                     tracker: AlertTracker, out_dir: Path) -> int:
    import aiohttp  # noqa: PLC0415
    from entropy_arb.cross.venues import ARCUS_API, discover, feeds_for  # noqa: PLC0415

    venues = {v.strip() for v in ns.venues.split(",") if v.strip()}
    symbols = {s.strip().upper() for s in ns.symbols.split(",") if s.strip()}
    async with aiohttp.ClientSession() as session:
        markets = await discover(session, only=venues)
    if symbols:
        markets = [m for m in markets if m.base.upper() in symbols]
    discovered = tuple(sorted(m.id for m in markets))
    required: tuple = ()
    for sym in (sorted(symbols) if symbols else []):
        required = tuple(sorted(set(required) | set(first_path_required_market_ids(sym))))
    feeds: Any = feeds_for(markets)
    pollers: dict[str, CalendarPoller] = {}
    for sym in sorted({m.base.upper() for m in markets}):
        market_name = f"{sym}-USD"

        def fetch_arcus(market_name: str = market_name) -> Any:
            import urllib.request  # noqa: PLC0415
            url = f"{ARCUS_API}/v1/corporateActions/{market_name}"
            with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310
                return json.loads(resp.read().decode())

        def parse_arcus(body: Any, market_name: str = market_name,
                        sym: str = sym) -> tuple:
            return parse_arcus_actions(
                body, market=market_name, security_id=sym, received_ts=0,
                received_seq=0, source_ref=f"arcus:{market_name}")

        pollers[sym] = CalendarPoller(f"arcus:{market_name}", fetch_arcus,
                                      parse_arcus, min_interval_sec=3600)

    seq = [0]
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
                seq[0] += 1
                q = leg_quote_from_snapshot(
                    m.id, snap, received_seq=seq[0],
                    received_ts_ms=int(time.time() * 1000),
                    fast_levels=provenance_fast_levels(feed))
                if q is not None:
                    quotes.append(q)
            revisions: tuple = ()
            sources: dict[str, Any] = {}
            for sym, poller in pollers.items():
                polled = poller.refresh(now_ts, next_seq=seq[0] + 1)
                seq[0] = polled.next_seq
                revisions = revisions + polled.revisions
                sources[poller.health(now_ts).name] = dataclasses.asdict(
                    poller.health(now_ts))
            # Best-effort predicted-funding probes (recorded, never blocking
            # the tick; UNKNOWN reasons stay visible in the JSONL record).
            try:
                hl_rows = fetch_hl_predicted_fundings()
                probe = hl_predicted_funding(hl_rows, "BTC")
                sources["hl:predictedFundings:probe"] = {
                    "rate": probe.rate, "reasons": list(probe.reasons)}
            except Exception as exc:  # noqa: BLE001 - probe only
                sources["hl:predictedFundings:probe"] = {"error": repr(exc)}
            for m in markets:
                if m.venue == "binance":
                    try:
                        pred = binance_predicted_funding(
                            fetch_binance_premium_index(f"{m.base}USDT"))
                        sources[f"binance:{m.id}"] = {
                            "rate": pred.rate, "reasons": list(pred.reasons)}
                    except Exception as exc:  # noqa: BLE001 - probe only
                        sources[f"binance:{m.id}"] = {"error": repr(exc)}
            plan = build_recording_plan((), discovered_market_ids=discovered,
                                        required_market_ids=required,
                                        now_ts=now_ts)
            view = DividendView(cursor_seq=seq[0], revisions=revisions,
                                quotes=tuple(quotes), recording_plan=plan)
            emit_tick(now_ts, view, cfg, tracker, out_dir, extra=sources)
            tick += 1
            if ns.once:
                break
            if ns.duration is not None and time.time() - start >= ns.duration:
                break
            if ns.duration is not None and time.time() - start + cfg.alert_cadence_sec >= ns.duration:
                break  # next tick would start at/after the limit; don't sleep into it
            await asyncio.sleep(float(cfg.alert_cadence_sec))
    finally:
        for task in tasks:
            task.cancel()
    return 0


def main(argv: Optional[list] = None, *, provider: Optional[ViewProvider] = None,
         now_fn: Callable[[], float] = time.time,
         sleep_fn: Callable[[float], None] = time.sleep) -> int:
    ns = parse_args(argv)
    cfg = build_config(ns)
    out_dir = Path(ns.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    for line in startup_lines(ns, cfg):
        print(line)
    tracker = load_tracker(out_dir, cfg, print)
    if provider is not None:
        return run_loop(provider, cfg, tracker, out_dir, once=ns.once,
                        duration=ns.duration, now_fn=now_fn, sleep_fn=sleep_fn)
    return asyncio.run(_live_main(ns, cfg, tracker, out_dir))


if __name__ == "__main__":
    sys.exit(main())
