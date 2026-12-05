"""Safely stop or resume the Ondo LP maker service.

Subcommands:
  stop    Quiesce quote.ahead_depth_min_usd, wait until open exposure hedges
          flat (without killing an active L2 hedge), stop the service, and
          cancel all Ondo orders via REST.
  resume  Confirm stopped, check/ack latched risk before altering the config,
          restore quote.ahead_depth_min_usd, start the service, and confirm an
          accepted passive Ondo quote.
  restart stop, then resume at the depth stop quiesced (else 1000); skips resume's
          redundant position read.

  .venv/bin/python tools/maker_ctl.py stop [--disable-timer] [--timeout 180]
  .venv/bin/python tools/maker_ctl.py resume [--depth 1000] [--ack-risk] [--enable-timer]
  .venv/bin/python tools/maker_ctl.py restart [--depth D] [--ack-risk] [--timeout 180]

Exit codes:
  stop:   0 flat and stopped; 2 stopped with dust (< Lighter min notional);
          1 aborted, unhedged, or unexpected passive quote after restart.
  resume: 0 quoting (accepted passive Ondo order); 1 aborted;
          3 started cleanly, no accepted passive quote within --quote-timeout.
  restart: stop's exit code if it is 1, else resume's.
"""
from __future__ import annotations

import argparse
import asyncio
import atexit
from dataclasses import dataclass
from enum import Enum
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.risk import HALT, L2, L3, NAMES  # noqa: E402

NO_QUOTE_DEPTH = 1_000_000_000_000_000
DEPTH_LINE = re.compile(
    r"^(\s*ahead_depth_min_usd:\s*)([0-9_]+(?:\.[0-9_]*)?(?:[eE][+-]?[0-9_]+)?)([ \t]*(?:#.*)?)$",
    re.M,
)
_LATCHED_LEVELS = (NAMES[L2], NAMES[L3], NAMES[HALT])
_HALT_LEVEL = NAMES[HALT]


def _format_latched(lat: List[Dict[str, Any]]) -> str:
    return ", ".join(f"{e['level']} {e.get('trigger')}" for e in lat)


def _has_halt(lat: List[Dict[str, Any]]) -> bool:
    return any(e.get("level") == _HALT_LEVEL for e in lat)


def _is_passive_place_intent(e: LedgerEvent, market: str, hedge_venue: str = "lighter") -> bool:
    return (
        e.kind == "intent"
        and e.market == market
        and e.venue != hedge_venue
        and e.data.get("action") == "place"
        and not e.data.get("ioc", False)
    )


class Exposure(str, Enum):
    FLAT = "flat"
    DUST = "dust"
    OPEN = "open"


@dataclass(frozen=True)
class LedgerEvent:
    seq: int
    kind: str
    market: Optional[str]
    venue: Optional[str]
    coid: Optional[str]
    data: Dict[str, Any]


def depth_of(text: str) -> float:
    """Parse quote.ahead_depth_min_usd from raw YAML text."""
    hits = DEPTH_LINE.findall(text)
    if len(hits) != 1:
        raise ValueError(f"expected one ahead_depth_min_usd line, found {len(hits)}")
    return float(hits[0][1])


def quiesce_config_text(text: str) -> Tuple[str, Optional[float]]:
    """Return (quiesced YAML text, prior depth); prior depth is None when already quiesced."""
    old = depth_of(text)
    if old >= NO_QUOTE_DEPTH:
        return text, None
    return DEPTH_LINE.sub(lambda m: f"{m.group(1)}{NO_QUOTE_DEPTH}{m.group(3)}", text), old


def restore_config_text(text: str, depth: float) -> Tuple[str, float]:
    """Return (YAML text with ahead_depth_min_usd set to depth, previous value)."""
    if not 0 < depth < NO_QUOTE_DEPTH:
        raise ValueError(f"depth {depth:g} is not a quoting value")
    old = depth_of(text)
    value = str(int(depth)) if float(depth).is_integer() else repr(depth)
    return DEPTH_LINE.sub(lambda m: f"{m.group(1)}{value}{m.group(3)}", text), old


def write_validated_config(config_path: str, new_text: str) -> None:
    """Write new_text when changed, validate via load_maker_config, restore on error."""
    with open(config_path) as f:
        original = f.read()
    if new_text != original:
        with open(config_path, "w") as f:
            f.write(new_text)
    try:
        load_maker_config(config_path)
    except Exception as exc:
        if new_text != original:
            with open(config_path, "w") as f:
                f.write(original)
        raise SystemExit(f"ABORT: config invalid, file restored: {exc}") from exc


def classify_exposure(ondo_pos: float, hedge_pos: float, px: Optional[float],
                      dust_usd: float) -> Exposure:
    """Classify net position as flat, dust (< dust_usd), or open. Unknown price fails safe to open."""
    net = ondo_pos + hedge_pos
    if abs(net) < 1e-9:
        return Exposure.FLAT
    if px is None or px <= 0:
        return Exposure.OPEN
    return Exposure.DUST if abs(net) * px < dust_usd else Exposure.OPEN


class ReadOnlyLedger:
    """Read-only SQLite ledger helper (never opens or creates the DB read-write)."""

    def __init__(self, path: str) -> None:
        self.path = path

    def _query(self, sql: str, args: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
        if not os.path.exists(self.path):
            return []
        c = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def max_seq(self) -> int:
        rows = self._query("select coalesce(max(seq), 0) from events")
        return int(rows[0][0]) if rows else 0

    def events_after(self, seq: int) -> List[LedgerEvent]:
        rows = self._query(
            "select seq, kind, market, venue, coid, data from events where seq > ? order by seq",
            (seq,),
        )
        return [LedgerEvent(int(s), k, m, v, c, json.loads(d)) for s, k, m, v, c, d in rows]

    def latched_risk(self) -> List[Dict[str, Any]]:
        """Mirror entropy_arb.maker.core.latched_risk read-only."""
        out: List[Dict[str, Any]] = []
        rows = self._query(
            "select kind, data from events where kind in ('risk_ack', 'risk_level') order by seq"
        )
        for kind, raw in rows:
            e = json.loads(raw)
            if kind == "risk_ack":
                out = []
            elif e.get("active") and e.get("level") in _LATCHED_LEVELS:
                out.append(e)
        return out

    def last_fill_px(self, markets: Tuple[str, ...]) -> Optional[float]:
        if not markets:
            return None
        placeholders = ", ".join("?" for _ in markets)
        rows = self._query(
            f"select data from events where kind = 'fill' and market in ({placeholders}) "
            "order by seq desc limit 1",
            markets,
        )
        if not rows:
            return None
        px = float(json.loads(rows[0][0]).get("px") or 0.0)
        return px if px > 0 else None

    def passive_place_intents_after(self, seq: int, market: str,
                                    hedge_venue: str = "lighter") -> List[int]:
        """Seqs of non-IOC passive place intents on market after seq."""
        return [
            e.seq
            for e in self.events_after(seq)
            if _is_passive_place_intent(e, market, hedge_venue)
        ]

    def accepted_passive_quotes_after(self, seq: int, market: str,
                                      hedge_venue: str = "lighter") -> List[int]:
        """Seqs of accepted place_result events paired to non-IOC passive intents on market."""
        evs = self.events_after(seq)
        coids = {
            e.coid
            for e in evs
            if _is_passive_place_intent(e, market, hedge_venue) and e.coid is not None
        }
        if not coids:
            return []
        return [
            e.seq
            for e in evs
            if e.kind == "place_result"
            and e.market == market
            and e.venue != hedge_venue
            and e.coid in coids
            and e.data.get("result") == "accepted"
        ]


@dataclass(frozen=True)
class Target:
    config_path: str
    service: str
    maker_market: str
    hedge_market: str
    ledger: ReadOnlyLedger
    dust_usd: float


def load_target(config_path: str, service: str, dust_usd: float) -> Target:
    abs_cfg = os.path.abspath(config_path)
    cfg = load_maker_config(abs_cfg)[0]
    return Target(
        config_path=abs_cfg,
        service=service,
        maker_market=cfg["maker"]["market"],
        hedge_market=cfg["hedge"]["market"],
        ledger=ReadOnlyLedger(cfg["maker"]["ledger"]),
        dust_usd=dust_usd,
    )


def sh(*cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def say(msg: str) -> None:
    print(f"[{time.strftime('%T')}] {msg}", flush=True)


def service_state(service: str) -> Dict[str, str]:
    r = sh(
        "systemctl", "--user", "show", service,
        "-p", "ActiveState", "-p", "SubState", "-p", "NRestarts", "-p", "Result",
    )
    if r.returncode != 0:
        raise SystemExit(
            f"ABORT: systemctl show {service} failed (rc {r.returncode}): {r.stderr.strip()}"
        )
    out: Dict[str, str] = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    if "ActiveState" not in out:
        raise SystemExit(f"ABORT: systemctl show {service} returned no ActiveState")
    return out


def is_service_stopped(st: Mapping[str, str]) -> bool:
    return st.get("ActiveState") in ("inactive", "failed")


def is_service_healthy(st: Mapping[str, str]) -> bool:
    return st.get("ActiveState") == "active" and st.get("SubState") != "auto-restart"


def is_service_dead_or_restarting(st: Mapping[str, str]) -> bool:
    return (
        st.get("ActiveState") in ("failed", "inactive", "deactivating")
        or st.get("SubState") == "auto-restart"
        or int(st.get("NRestarts") or 0) > 0
    )


def count_rate_limited(log_text: str, venue: str = "ondo") -> Tuple[int, int]:
    """Return (venue_count, total_count) of rate_limited log lines."""
    venue_cnt = 0
    total = 0
    pat_sq = f"'venue': '{venue}'"
    pat_dq = f'"venue": "{venue}"'
    for line in log_text.splitlines():
        if "rate_limited" not in line:
            continue
        total += 1
        if pat_sq in line or pat_dq in line:
            venue_cnt += 1
    return venue_cnt, total


# Venue load() costs ~3.5s, so one loop + session + loaded venues serve every poll of the process.
_loop: Optional[asyncio.AbstractEventLoop] = None
_venues: Optional[Tuple[Any, Any, Any]] = None  # (aiohttp session, ondo, hedge); one target per process


async def _open_venues(target: Target) -> Tuple[Any, Any, Any]:
    global _venues
    if _venues is None:
        import aiohttp
        from dotenv import load_dotenv
        from entropy_arb.maker.venue_lighter import LighterHedgeVenue
        from entropy_arb.maker.venue_ondo import OndoVenue

        load_dotenv(os.path.join(ROOT, ".env"))
        s = aiohttp.ClientSession()
        ondo = OndoVenue.from_env(target.maker_market, s, sandbox=False)
        hedge = LighterHedgeVenue.from_env(s, target.hedge_market)
        _venues = (s, ondo, hedge)
        await asyncio.gather(ondo.load(), hedge.load())
    return _venues


async def _close_venues() -> None:
    global _venues
    if _venues is not None:
        s, _, hedge = _venues
        _venues = None
        try:
            await hedge.close()
        finally:
            await s.close()


async def read_positions(target: Target, *,
                         cancel: bool = False) -> Tuple[float, float, Optional[float]]:
    _, ondo, hedge = await _open_venues(target)
    if cancel:
        await ondo.cancel_all(target.maker_market)
    ondo_pos, hedge_pos = await asyncio.gather(
        ondo.position(target.maker_market),
        hedge.position(target.hedge_market),
    )
    ref_px: Optional[float] = None
    if abs(ondo_pos + hedge_pos) >= 1e-9:
        try:
            data = await hedge.base._get(
                "/api/v1/orderBookDetails",
                params={"market_id": hedge.base.market_id},
            )
            details = data.get("order_book_details") or []
            detail = next(
                (
                    d
                    for d in details
                    if int(d.get("market_id", -1)) == hedge.base.market_id
                    or d.get("symbol") == target.hedge_market
                ),
                None,
            )
            if detail and detail.get("last_trade_price"):
                px = float(detail["last_trade_price"])
                if px > 0:
                    ref_px = px
        except Exception:
            ref_px = None
    if ref_px is None:
        ref_px = target.ledger.last_fill_px((target.maker_market, target.hedge_market))
    return ondo_pos, hedge_pos, ref_px


def _close_venues_quietly(timeout: float) -> None:
    assert _loop is not None
    try:
        _loop.run_until_complete(asyncio.wait_for(_close_venues(), timeout))
    except Exception as exc:  # a failed close must not mask the retry or hang exit
        say(f"venue close failed: {exc!r}")


def poll_positions(target: Target, *,
                   cancel: bool = False) -> Tuple[float, float, Optional[float]]:
    global _loop
    if _loop is None:
        _loop = asyncio.new_event_loop()
        atexit.register(_loop.close)  # atexit runs LIFO: venues close first
        atexit.register(_close_venues_quietly, 10)
    for attempt in range(3):
        try:
            return _loop.run_until_complete(
                asyncio.wait_for(read_positions(target, cancel=cancel), 60))
        except Exception as exc:  # network blips: retry on fresh venues, then give up loudly
            say(f"position read failed ({attempt + 1}/3): {exc!r}")
            _close_venues_quietly(5)
            time.sleep(3)
    raise SystemExit("ABORT: cannot read venue positions; service left as is")


def wait_startup(led: ReadOnlyLedger, since: int, service: str, timeout: float,
                 *, poll_sec: float = 0.5) -> int:
    end = time.time() + timeout
    while time.time() < end:
        evs = led.events_after(since)
        run_seq = next((e.seq for e in evs if e.kind == "run"), None)
        if run_seq is not None and any(e.kind == "startup_ok" and e.seq > run_seq for e in evs):
            if is_service_healthy(service_state(service)):
                return run_seq
        if is_service_dead_or_restarting(service_state(service)):
            break
        time.sleep(poll_sec)
    raise SystemExit(
        f"ABORT: {service} did not reach startup_ok (latched risk or startup error).\n"
        f"  Check: journalctl --user -u {service} -n 50\n"
        "  A latched L2 needs: .venv/bin/python tools/maker_ctl.py resume --ack-risk"
    )


def cmd_stop(args: argparse.Namespace) -> int:
    return _stop(args)[0]


def _stop(args: argparse.Namespace) -> Tuple[int, Optional[float]]:
    """Return (exit code, ahead_depth_min_usd this call quiesced or None if already quiesced)."""
    target = load_target(args.config, args.service, args.dust_usd)
    st = service_state(target.service)
    active = is_service_healthy(st)

    o, h, px = poll_positions(target)
    exp = classify_exposure(o, h, px, target.dust_usd)
    say(f"service {'active' if active else st.get('ActiveState', 'inactive')}; "
        f"ondo {o} lighter {h} -> {exp.value}")

    # 1. Quiesce config first so any subsequent start/timer cannot quote.
    with open(target.config_path) as f:
        original = f.read()
    quiesced, old = quiesce_config_text(original)
    if old is None:
        say("config already quiesced (ahead_depth_min_usd >= NO_QUOTE_DEPTH)")
    else:
        write_validated_config(target.config_path, quiesced)
        say(f"quiesced quoting (ahead_depth_min_usd {old:g} -> {NO_QUOTE_DEPTH}); "
            f"resume: set back to {old:g}")

    # Re-read latched risk after poll_positions so an L2/HALT tripped mid-poll is never missed.
    lat = target.ledger.latched_risk()

    # 2. Decide whether to abort on HALT+open, leave active L2/L3 hedging, restart, or stop.
    run_seq: Optional[int] = None
    need_wait = False
    if active and _has_halt(lat) and exp == Exposure.OPEN:
        raise SystemExit(
            f"ABORT: service active under HALT ({_format_latched(lat)}) with open exposure "
            f"(ondo {o}, lighter {h}); HALT does not hedge — inspect and hedge manually."
        )
    elif active and _has_halt(lat):
        say(f"service active under HALT ({_format_latched(lat)}) with no open exposure; "
            "proceeding straight to stop")
    elif not active and exp == Exposure.OPEN and lat:
        raise SystemExit(
            f"ABORT: service inactive with open exposure (ondo {o}, lighter {h}) and latched risk "
            f"({_format_latched(lat)}); cannot auto-start to hedge. Inspect and resolve before "
            "resuming/hedging."
        )
    elif active and lat:
        say(f"latched risk active ({_format_latched(lat)}): keeping current process running to "
            "finish hedging (not restarting)")
        need_wait = True
    elif active or exp == Exposure.OPEN:
        since = target.ledger.max_seq()
        sh("systemctl", "--user", "reset-failed", target.service)
        r = sh("systemctl", "--user", "restart", target.service)
        if r.returncode:
            raise SystemExit(f"ABORT: restart failed: {r.stderr.strip()}")
        run_seq = wait_startup(target.ledger, since, target.service, 90.0)
        say(f"restarted quiesced (run seq {run_seq}); startup reconcile ok")
        need_wait = True

    # 3. Wait for flat (2 consecutive polls) or dust (2 consecutive polls >= 30s after entering dust).
    if need_wait:
        end = time.time() + args.timeout
        flat_polls, dust_polls = 0, 0
        dust_since: Optional[float] = None
        while True:
            if not is_service_healthy(service_state(target.service)):
                raise SystemExit(
                    f"ABORT: {target.service} exited while waiting for flat book "
                    f"(check: journalctl --user -u {target.service} -n 50)"
                )
            o, h, px = poll_positions(target)
            exp = classify_exposure(o, h, px, target.dust_usd)
            flat_polls = flat_polls + 1 if exp == Exposure.FLAT else 0
            if exp == Exposure.DUST:
                dust_polls += 1
                if dust_since is None:
                    dust_since = time.time()
            else:
                dust_polls = 0
                dust_since = None
            if flat_polls >= 2 or (
                dust_polls >= 2 and dust_since is not None and time.time() - dust_since >= 30.0
            ):
                break
            if time.time() > end:
                raise SystemExit(
                    f"ABORT: still {exp.value} after {args.timeout:g}s "
                    f"(ondo {o} lighter {h}); service left running quiesced"
                )
            time.sleep(3)

    # 4. Stop, optional disable timer, inspect post-restart quotes, final REST cancel + final read.
    r = sh("systemctl", "--user", "stop", target.service)
    if r.returncode:
        raise SystemExit(f"ABORT: stop failed: {r.stderr.strip()}")
    if args.disable_timer:
        tr = sh("systemctl", "--user", "disable", "--now", f"{target.service}.timer")
        if tr.returncode:
            raise SystemExit(f"ABORT: disable timer failed: {tr.stderr.strip()}")
        say(f"{target.service}.timer disabled")

    unexpected_quotes: List[int] = []
    if run_seq is not None:
        unexpected_quotes = target.ledger.passive_place_intents_after(
            run_seq, target.maker_market
        )
        if unexpected_quotes:
            say(f"ERROR: {len(unexpected_quotes)} passive Ondo place intents after quiesced "
                f"restart (seq {unexpected_quotes[:5]})")

    o, h, px = poll_positions(target, cancel=True)
    exp = classify_exposure(o, h, px, target.dust_usd)
    say(f"stopped; Ondo orders cancelled; ondo {o} lighter {h} net {o + h:+.6f} -> {exp.value}")
    timer = sh("systemctl", "--user", "is-active", f"{target.service}.timer").stdout.strip()
    say(f"{target.service}.timer: {timer} (config stays quiesced; a timer start will not quote)")

    if exp == Exposure.OPEN:
        print("UNHEDGED: hedge by hand or start the service quiesced again", file=sys.stderr)
        return 1, old
    if unexpected_quotes:
        print(
            f"ERROR: unexpected passive Ondo place intents seq {unexpected_quotes[:5]}",
            file=sys.stderr,
        )
        return 1, old
    return (2 if exp == Exposure.DUST else 0), old


def _rollback_resume(target: Target, rollback_text: str, restored_text: str) -> None:
    sh("systemctl", "--user", "stop", target.service)
    if restored_text != rollback_text:
        with open(target.config_path, "w") as f:
            f.write(rollback_text)


def cmd_resume(args: argparse.Namespace) -> int:
    return _resume(args, args.depth)


def _resume(args: argparse.Namespace, depth: float, *, read_positions: bool = True) -> int:
    # 1. Service must be stopped (allowlist rejects active, transitional, auto-restart, unknown).
    st = service_state(args.service)
    if not is_service_stopped(st):
        raise SystemExit(
            f"ABORT: {args.service} is not stopped ({st.get('ActiveState')}/{st.get('SubState')}); "
            "stop it first (.venv/bin/python tools/maker_ctl.py stop)"
        )

    # 2. Load target read-only and prepare restored config in memory (do not write disk yet).
    target = load_target(args.config, args.service, args.dust_usd)
    with open(target.config_path) as f:
        original = f.read()
    restored_text, old = restore_config_text(original, depth)
    rollback_text = original

    # 3. Read current positions before risk ack / start (restart: stop just read them).
    if read_positions:
        o, h, px = poll_positions(target)
        exp = classify_exposure(o, h, px, target.dust_usd)
        say(f"ondo {o} lighter {h} net {o + h:+.6f} -> {exp.value}"
            + ("  (the service will hedge the gap on start)" if exp == Exposure.OPEN else ""))

    # 4. Check/ack latched risk while config on disk is quiesced.
    lat = target.ledger.latched_risk()
    if lat:
        names = _format_latched(lat)
        if not args.ack_risk:
            raise SystemExit(f"ABORT: latched risk ({names}); inspect it, then rerun with --ack-risk")
        if depth_of(original) < NO_QUOTE_DEPTH:
            rollback_text, _ = quiesce_config_text(original)
            write_validated_config(target.config_path, rollback_text)
            say("quiesced config before --ack-risk step")
        say(f"acknowledging latched risk: {names}")
        cmd = [
            sys.executable, "-m", "entropy_arb.maker.runner",
            "--config", target.config_path, "--ack-risk", "--max-steps", "1",
            "--skip-eligibility",
        ]
        ack_since = target.ledger.max_seq()
        try:
            r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired as exc:
            raise SystemExit(
                "ABORT: ack step timed out (outside weekend window, pre-open wait blocks runner)"
            ) from exc
        ack_kinds = [e.kind for e in target.ledger.events_after(ack_since)]
        if r.returncode or target.ledger.latched_risk() or "startup_ok" not in ack_kinds \
                or "step failed" in r.stderr:
            raise SystemExit(
                f"ABORT: ack step failed (rc {r.returncode}): {r.stderr.strip()[-600:]}"
            )
        say("risk acknowledged; one-step reconcile ok")

    # 5. Write and validate restored config.
    write_validated_config(target.config_path, restored_text)
    say(f"ahead_depth_min_usd {old:g} -> {depth:g}")

    # 6. Start service and wait for new run + startup_ok; roll back config and stop on failure.
    since = target.ledger.max_seq()
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    sh("systemctl", "--user", "reset-failed", target.service)
    r = sh("systemctl", "--user", "start", target.service)
    if r.returncode:
        _rollback_resume(target, rollback_text, restored_text)
        raise SystemExit(f"ABORT: start failed: {r.stderr.strip()}")
    try:
        run_seq = wait_startup(target.ledger, since, target.service, 90.0)
    except SystemExit:
        _rollback_resume(target, rollback_text, restored_text)
        raise
    say(f"started (run seq {run_seq}); startup reconcile ok; waiting for accepted Ondo quote "
        "(basis warm-up ~1 min)")

    # 7. Enable timer only after startup_ok succeeds so Persistent=true cannot race start/since.
    if args.enable_timer:
        tr = sh("systemctl", "--user", "enable", "--now", f"{target.service}.timer")
        if tr.returncode:
            raise SystemExit(f"ABORT: enable timer failed: {tr.stderr.strip()}")
        say(f"{target.service}.timer enabled")

    # 8. Wait for first accepted passive Ondo order.
    end = time.time() + args.quote_timeout
    accepted: List[int] = []
    while True:
        accepted = target.ledger.accepted_passive_quotes_after(run_seq, target.maker_market)
        if accepted or not is_service_healthy(service_state(target.service)):
            break
        if time.time() >= end:
            break
        time.sleep(1)

    # 9. Report Ondo and total rate_limited counts.
    rl = sh("journalctl", "--user", "-u", target.service, "--since", started, "--no-pager", "-o", "cat")
    if rl.returncode:
        say(f"WARNING: journalctl failed (rc {rl.returncode}): {rl.stderr.strip()}")
    else:
        ondo_rl, total_rl = count_rate_limited(rl.stdout, "ondo")
        say(f"rate_limited since start: ondo={ondo_rl} total={total_rl}")

    # 10. Final status check.
    final_st = service_state(target.service)
    say(f"service {final_st.get('ActiveState', 'unknown')}/{final_st.get('SubState', 'unknown')}")
    if not is_service_healthy(final_st):
        raise SystemExit(
            f"ABORT: service unhealthy after start; check: journalctl --user -u {target.service} -n 50"
        )
    if not accepted:
        say(f"WARNING: no accepted passive Ondo order within {args.quote_timeout:g}s "
            "(book thin, guard, or position cap)")
        return 3
    say(f"quoting (first accepted order seq {accepted[0]}). Stop with: "
        ".venv/bin/python tools/maker_ctl.py stop")
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    rc, quiesced = _stop(args)
    if rc == 1:
        return rc
    depth = args.depth if args.depth is not None else (quiesced or 1000.0)
    return _resume(args, depth, read_positions=False)  # stop's final read just ran


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=os.path.join(ROOT, "live", "config-maker.yaml"))
    common.add_argument("--service", default="ondo-maker")
    common.add_argument("--dust-usd", type=float, default=10.0,
                        help="Lighter min order notional (below this is unhedgeable dust)")

    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    stop_opts = argparse.ArgumentParser(add_help=False)
    stop_opts.add_argument("--timeout", type=float, default=180.0,
                           help="seconds to wait for a flat book")
    resume_opts = argparse.ArgumentParser(add_help=False)
    resume_opts.add_argument("--ack-risk", action="store_true",
                             help="acknowledge a latched L2/L3/HALT first")
    resume_opts.add_argument("--quote-timeout", type=float, default=240.0,
                             help="seconds to wait for the first accepted passive quote")

    s = sub.add_parser("stop", parents=[common, stop_opts],
                       help="quiesce quoting, let open fills hedge flat, then stop service")
    s.add_argument("--disable-timer", action="store_true",
                   help="also disable <service>.timer")
    s.set_defaults(func=cmd_stop)

    r = sub.add_parser("resume", parents=[common, resume_opts],
                       help="restore quoting depth, start service, confirm accepted Ondo quote")
    r.add_argument("--depth", type=float, default=1000.0,
                   help="ahead_depth_min_usd to restore")
    r.add_argument("--enable-timer", action="store_true",
                   help="also enable <service>.timer after startup")
    r.set_defaults(func=cmd_resume)

    rs = sub.add_parser("restart", parents=[common, stop_opts, resume_opts],
                        help="stop, then resume")
    rs.add_argument("--depth", type=float,
                    help="ahead_depth_min_usd to restore (default: the depth stop quiesced, else 1000)")
    rs.set_defaults(func=cmd_restart, disable_timer=False, enable_timer=False)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
