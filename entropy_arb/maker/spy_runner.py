"""SPY live entry, systemd watchdog, monitoring, and one-command preflight (ticket 11).

Runs one asyncio process for Arcus `SPY-USD` maker + Lighter RH `SPY` taker hedge:

    python -m entropy_arb.maker.spy_runner --config live/config-spy.yaml --preflight
    python -m entropy_arb.maker.spy_runner --config live/config-spy.yaml --status
    python -m entropy_arb.maker.spy_runner --find-telegram-chat
    python -m entropy_arb.maker.spy_runner --config live/config-spy.yaml [--ack-risk]

Exit codes:
- `--preflight` / `--status`: 0 all checks PASS/healthy, 1 any FAIL/unreadable.
- `--find-telegram-chat`: 0 >=1 chat discovered, 1 empty/error.
- Live daemon: 0 clean shutdown, 2 startup refused (reconcile gap or unacknowledged L2/L3/HALT),
  3 preflight or venue initialization failed.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import email.utils
import json
import logging
import os
import signal
import socket
import sqlite3
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import aiohttp
from dotenv import load_dotenv

from entropy_arb.maker.alert import discover_telegram_chats, render_telegram_discovery, telegram_from_env
from entropy_arb.maker.config import load_spy_config, spy_boost_window, spy_corporate_watch
from entropy_arb.maker.core import Core, StartupError, git_commit, latched_risk, record_run
from entropy_arb.maker.corporate import CorporateWatch
from entropy_arb.maker.ledger import Ledger
from entropy_arb.maker.ratelimit import RateLimitedVenue
from entropy_arb.maker.risk import HALT, L1, L2, L3, NAMES, REDUCE_ONLY
from entropy_arb.maker.runner import _alert_or_log, _cancel_all
from entropy_arb.maker.strategy_spy import SAMPLED_PARAMS, decide as decide_spy
from entropy_arb.maker.venue import Venue
from entropy_arb.maker.venue_arcus import MAINNET_BASE, ArcusVenue
from entropy_arb.maker.venue_lighter import LighterHedgeVenue
from tools.spy_depth_sampler import CoverageStats, check_coverage

log = logging.getLogger("spy.runner")
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ADMISSION_DOC = (
    ROOT / ".scratch" / "spy-maker-hedge-build" / "assets" / "admission-backfill-2026-11-15.md"
)
REPLAY_LEDGER_NAMES = ("spy-replay.db", "maker-replay.db")
TAIPEI = ZoneInfo("Asia/Taipei")

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"
TICK_SEC = 1.0
MONITOR_INTERVAL_SEC = 60.0
LIMIT_RETRIES = 5
STEP_ERRORS_BEFORE_CANCEL = 3
CLOCK_SKEW_LIMIT_SEC = 5.0
MIN_ARCUS_ORDER_POOL = 100
MIN_ARCUS_CANCEL_POOL = 500
WARN_ARCUS_CANCEL_POOL = 2000
MAX_FULL_POS_MARGIN_FRAC = 0.40

Alert = Optional[Callable[[str], Awaitable[None]]]


def _log_rate_limit(event: str, **data: Any) -> None:
    log.warning("rate limiter: %s %s", event, data)


class SdNotifier:
    """Minimal sd_notify(3) datagram client over `$NOTIFY_SOCKET`."""

    def __init__(self, notify_socket: Optional[str] = None) -> None:
        self.address = os.getenv("NOTIFY_SOCKET") if notify_socket is None else notify_socket

    def notify(self, state: str) -> bool:
        if not self.address:
            return False
        addr = "\0" + self.address[1:] if self.address.startswith("@") else self.address
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.sendto(state.encode(), addr)
            return True
        except OSError as exc:
            log.warning("sd_notify %r failed: %s", state, exc)
            return False


@dataclass(frozen=True)
class PreflightCheck:
    name: str
    status: str  # PASS / FAIL / WARN
    detail: str


@dataclass(frozen=True)
class PreflightReport:
    mode: str
    config_hash: str
    commit: str
    checks: Tuple[PreflightCheck, ...]

    @property
    def ok(self) -> bool:
        return all(c.status != FAIL for c in self.checks)


@dataclass
class PreflightProbes:
    """Injectable read-only probes so preflight is fully testable offline."""

    arcus_meta: Optional[Callable[[], Awaitable[Mapping[str, Any]]]] = None
    rh_details: Optional[Callable[[], Awaitable[Mapping[str, Any]]]] = None
    arcus_rate_limit: Optional[Callable[[], Awaitable[Mapping[str, Any]]]] = None
    rh_account_limits: Optional[Callable[[], Awaitable[Mapping[str, Any]]]] = None
    arcus_equity: Optional[Callable[[], Awaitable[Optional[Tuple[float, float]]]]] = None
    rh_equity: Optional[Callable[[], Awaitable[Optional[Tuple[float, float]]]]] = None
    rh_imf: Optional[Callable[[], Awaitable[Tuple[float, Mapping[str, Any]]]]] = None
    dead_man: Optional[Callable[[], Awaitable[None]]] = None
    clock_sync: Optional[Callable[[], Awaitable[Tuple[bool, Dict[str, Optional[float]]]]]] = None
    coverage: Optional[Callable[[str], CoverageStats]] = None
    admission_doc: Optional[Path] = DEFAULT_ADMISSION_DOC
    telegram_configured: Optional[bool] = None
    ping_telegram: Optional[Callable[[], Awaitable[None]]] = None


def _arcus_pool_remaining(rl: Mapping[str, Any], pool: str) -> int:
    entry = rl.get(pool) or {}
    return int(entry.get("cap") or 0) - int(entry.get("used") or 0)


def _venue_base_url(venue: Any, kind: str, default: str) -> str:
    if kind == "arcus":
        rest = getattr(venue, "rest", None)
        creds = getattr(rest, "creds", None)
        return str(getattr(creds, "base_url", default))
    base = getattr(venue, "base", None)
    profile = getattr(base, "profile", None)
    return str(getattr(profile, "api_url", default))


def _check_sqlite_writable(ledger_path: str) -> None:
    if ledger_path == ":memory:":
        return
    p = Path(ledger_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=2.0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
    finally:
        conn.close()


async def _http_date_skew(session: aiohttp.ClientSession, url: str) -> Optional[float]:
    t0 = time.time()
    async with session.get(url, headers={"User-Agent": "entropy-arb-preflight/1"},
                           timeout=aiohttp.ClientTimeout(total=5.0)) as resp:
        t1 = time.time()
        date_hdr = resp.headers.get("Date")
        if not date_hdr:
            return None
        parsed = email.utils.parsedate_to_datetime(date_hdr)
        return parsed.timestamp() - (t0 + t1) / 2.0


async def _default_clock_sync(arcus_base: str, rh_base: str, market: str) -> Tuple[bool, Dict[str, Optional[float]]]:
    ntp_ok = False
    try:
        proc = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True, text=True, timeout=3.0, check=False,
        )
        ntp_ok = proc.returncode == 0 and proc.stdout.strip().lower() == "yes"
    except OSError:
        ntp_ok = False
    skews: Dict[str, Optional[float]] = {"arcus": None, "rh": None}
    async with aiohttp.ClientSession() as sess:
        for key, url in (
            ("arcus", f"{arcus_base.rstrip('/')}/v1/markets?market={market}"),
            ("rh", f"{rh_base.rstrip('/')}/api/v1/orderBookDetails?market_id=26"),
        ):
            try:
                skews[key] = await _http_date_skew(sess, url)
            except Exception as exc:  # noqa: BLE001
                log.warning("clock probe %s failed: %s", key, exc)
                skews[key] = None
    return ntp_ok, skews


def _check_config_meta(cfg: Mapping[str, Any], cfg_hash: str, commit: str) -> PreflightCheck:
    issues: List[str] = []
    ledger_name = Path(cfg["maker"]["ledger"]).name
    if ledger_name in REPLAY_LEDGER_NAMES:
        issues.append(f"ledger={ledger_name} points at replay db")
    stale_sec = float(cfg["quote"]["t_stale_book_sec"])
    if stale_sec > 5.0:
        issues.append(f"t_stale_book_sec={stale_sec:g} > 5s live limit")
    margin_l2 = float(cfg["risk"]["margin_l2"])
    if abs(margin_l2 - 0.6) > 1e-9:
        issues.append(f"margin_l2={margin_l2:g} != 0.6")
    verified = bool(cfg["boost_window"]["verified"])
    head = f"config_hash={cfg_hash[:12]} commit={commit[:12]} boost_verified={verified}"
    if issues:
        return PreflightCheck("config_meta", FAIL, f"{head}; {'; '.join(issues)}")
    if not verified:
        return PreflightCheck("config_meta", WARN, f"{head}; boost_window unverified (new opening blocked)")
    return PreflightCheck("config_meta", PASS, head)


async def _check_admission(
    cfg: Mapping[str, Any],
    arcus: Any,
    rh: Any,
    corporate: Optional[CorporateWatch],
    probes: PreflightProbes,
    clock: Callable[[], float],
) -> Tuple[PreflightCheck, Optional[float]]:
    market, hedge_market = cfg["maker"]["market"], cfg["hedge"]["market"]
    prov = cfg.get("provenance") or {}
    if not str(prov.get("source") or "").strip() or any(not str(prov.get(k) or "").strip() for k in SAMPLED_PARAMS):
        return PreflightCheck("admission", FAIL, "missing provenance entry for sampled params"), None
    doc_ver = "untracked"
    if probes.admission_doc is not None:
        if not probes.admission_doc.exists() or probes.admission_doc.stat().st_size == 0:
            return PreflightCheck("admission", FAIL, f"missing admission doc {probes.admission_doc}"), None
        doc_ver = probes.admission_doc.name
    cached_imf: Optional[float] = None
    try:
        if probes.arcus_meta is not None:
            ameta = await probes.arcus_meta()
        elif getattr(arcus, "info", None):
            ameta = arcus.info
        else:
            data = await arcus.rest.markets(market)
            ameta = next((m for m in (data.get("markets") or [])
                          if str(m.get("marketDisplayName", "")).upper() == market.upper()), {})
        if str(ameta.get("marketDisplayName", "")).upper() != market.upper():
            return PreflightCheck("admission", FAIL, f"Arcus market mismatch: {ameta!r}"), None
        if int(ameta.get("marketId") or -1) <= 0:
            return PreflightCheck("admission", FAIL, f"Arcus {market} invalid marketId={ameta.get('marketId')}"), None
        if str(ameta.get("status") or "").upper() != "ONLINE":
            return PreflightCheck("admission", FAIL, f"Arcus {market} status={ameta.get('status')}"), None
        for k in ("stepSize", "minOrderSize", "minOrderNotional", "tickSize"):
            if float(ameta.get(k) or 0.0) <= 0:
                return PreflightCheck("admission", FAIL, f"Arcus {market} invalid {k}={ameta.get(k)!r}"), None

        if probes.rh_details is not None:
            rdet = await probes.rh_details()
        else:
            cached_imf, rdet = await rh.market_imf()
        if str(rdet.get("symbol") or "").upper() != hedge_market.upper():
            return PreflightCheck("admission", FAIL, f"RH symbol mismatch: {rdet.get('symbol')!r}"), cached_imf
        if rdet.get("market_type") not in (None, "perp"):
            return PreflightCheck("admission", FAIL, f"RH {hedge_market} non-perp market_type={rdet.get('market_type')!r}"), cached_imf
        rh_mid = int(rdet.get("market_id") or -1)
        reviewed = bool((cfg.get("corporate") or {}).get("reviewed_action_ids"))
        if rh_mid <= 0 or (hedge_market.upper() == "SPY" and not reviewed and rh_mid != 26):
            return PreflightCheck("admission", FAIL, f"RH SPY market_id={rdet.get('market_id')} unexpected"), cached_imf
        if str(rdet.get("status") or "") != "active":
            return PreflightCheck("admission", FAIL, f"RH {hedge_market} status={rdet.get('status')}"), cached_imf
        frozen = bool(rdet.get("is_frozen"))
        fro = bool(rdet.get("force_reduce_only") or (rdet.get("market_config") or {}).get("force_reduce_only"))
        if frozen or fro:
            return PreflightCheck("admission", FAIL, f"RH {hedge_market} restricted (frozen={frozen}, ro={fro})"), cached_imf
        if abs(float(rdet.get("multiplier") or 0.0) - 1.0) > 1e-9:
            return PreflightCheck("admission", FAIL, f"RH {hedge_market} multiplier={rdet.get('multiplier')!r} != 1"), cached_imf
    except Exception as exc:  # noqa: BLE001
        return PreflightCheck("admission", FAIL, f"venue metadata probe failed: {exc}"), cached_imf

    if corporate is not None:
        now = clock()
        await corporate.refresh(now)
        block = corporate.opening_block(now)
        if block is not None:
            if block.startswith(("dividend_window:", "value_event:")):
                return PreflightCheck("admission", WARN, f"doc={doc_ver} src={prov['source']}; corporate calendar ok; opening paused ({block})"), cached_imf
            return PreflightCheck("admission", FAIL, f"corporate calendar unhealthy ({block})"), cached_imf
    return PreflightCheck("admission", PASS, f"doc={doc_ver} src={prov['source']}; Arcus {market} ONLINE & RH {hedge_market}({rh_mid}) active (mult=1, corp ok)"), cached_imf


def _check_coverage_gate(
    cfg: Mapping[str, Any],
    strict_ops: bool,
    probes: PreflightProbes,
    clock: Callable[[], float],
) -> PreflightCheck:
    path = cfg["replay"]["depth_csv"]
    stats = (probes.coverage(path) if probes.coverage is not None
             else check_coverage(path, gap_min=5, max_age_min=10, now=clock()))
    if stats.ok and stats.age_min is not None:
        detail = (f"aligned={stats.total_both}m (rth={stats.by_session['rth']}, "
                  f"offhours={stats.by_session['offhours']}, weekend={stats.by_session['weekend']}), "
                  f"age={stats.age_min:.1f}m, gaps>5m={len(stats.gaps)}")
        return PreflightCheck("sampler_coverage", PASS, detail)
    msg = (f"no aligned samples in {path}" if stats.age_min is None
           else f"last sample {stats.age_min:.1f}m ago (>10m) in {path}")
    return PreflightCheck("sampler_coverage", FAIL if strict_ops else WARN, msg)


async def _check_clock(
    arcus: Any,
    rh: Any,
    market: str,
    probes: PreflightProbes,
) -> PreflightCheck:
    try:
        if probes.clock_sync is not None:
            ntp_ok, skews = await probes.clock_sync()
        else:
            arcus_base = _venue_base_url(arcus, "arcus", MAINNET_BASE)
            rh_base = _venue_base_url(rh, "rh", "https://api.rh.lighter.xyz")
            ntp_ok, skews = await _default_clock_sync(arcus_base, rh_base, market)
    except Exception as exc:  # noqa: BLE001
        return PreflightCheck("clock_sync", FAIL, f"clock probe failed: {exc}")
    bad = [k for k in ("arcus", "rh") if skews.get(k) is None or abs(float(skews[k] or 0.0)) > CLOCK_SKEW_LIMIT_SEC]
    skew_txt = ", ".join(
        f"{k}={'n/a' if skews.get(k) is None else f'{skews[k]:+.2f}s'}" for k in ("arcus", "rh")
    )
    if not ntp_ok or bad:
        return PreflightCheck("clock_sync", FAIL, f"ntp_synced={ntp_ok}; {skew_txt}")
    return PreflightCheck("clock_sync", PASS, f"ntp_synced=yes; {skew_txt}")


def _check_ledger_gate(
    cfg: Mapping[str, Any],
    ledger: Optional[Ledger],
    ack_risk: bool,
    *,
    check_latch: bool = True,
) -> PreflightCheck:
    path = cfg["maker"]["ledger"]
    try:
        _check_sqlite_writable(path)
    except Exception as exc:  # noqa: BLE001
        return PreflightCheck("ledger", FAIL, f"{path} not writable: {exc}")
    if not check_latch:
        return PreflightCheck("ledger", PASS, f"{path} writable")
    owned = False
    led = ledger
    if led is None and path != ":memory:" and Path(path).exists():
        led = Ledger(path)
        owned = True
    try:
        latched = latched_risk(led) if led is not None else []
    finally:
        if owned and led is not None:
            led.close()
    if latched and not ack_risk:
        names = ", ".join(f"{e['level']}:{e['trigger']}" for e in latched)
        return PreflightCheck("ledger", FAIL, f"unacknowledged latched risk ({names}); pass --ack-risk")
    return PreflightCheck("ledger", PASS, f"{path} writable; latched={len(latched)} ack={ack_risk}")


async def _check_books_fresh(
    cfg: Mapping[str, Any],
    arcus: Venue,
    rh: Venue,
    book_timeout: float,
    clock: Callable[[], float],
) -> PreflightCheck:
    market, hedge_market = cfg["maker"]["market"], cfg["hedge"]["market"]
    stale_lim = float(cfg["quote"]["t_stale_book_sec"])

    def _ready() -> Tuple[bool, str]:
        now = clock()
        parts: List[str] = []
        ok = True
        for label, v, mkt in (("arcus", arcus, market), ("rh", rh, hedge_market)):
            bk = v.book(mkt)
            bid, ask, mid = bk.best_bid(), bk.best_ask(), bk.mid()
            age = now - bk.alive_ts if bk.alive_ts else float("inf")
            down = v.disconnected_at()
            if bid is None or ask is None or mid is None or bid >= ask or down is not None or age > stale_lim:
                ok = False
            parts.append(f"{label}(mid={mid},age={age:.1f}s,down={down is not None})")
        return ok, "; ".join(parts)

    ok, detail = _ready()
    deadline = time.monotonic() + max(0.0, book_timeout)
    while not ok and time.monotonic() < deadline:
        await asyncio.sleep(0.2)
        ok, detail = _ready()
    return PreflightCheck("books_fresh", PASS if ok else FAIL, detail)


async def _check_deadman(arcus: Any, disarm_after: bool, probes: PreflightProbes) -> PreflightCheck:
    try:
        if probes.dead_man is not None:
            await probes.dead_man()
        else:
            if not hasattr(arcus, "refresh_dead_man"):
                return PreflightCheck("dead_man", FAIL, "passive venue does not support refresh_dead_man")
            await arcus.refresh_dead_man()
            if disarm_after:
                await arcus.refresh_dead_man(disarm=True)
        detail = ("signed scheduleCancel armed and immediately disarmed (0 orders)"
                  if disarm_after else "signed scheduleCancel armed")
        return PreflightCheck("dead_man", PASS, detail)
    except Exception as exc:  # noqa: BLE001
        return PreflightCheck("dead_man", FAIL, f"scheduleCancel failed: {exc}")


async def _check_rate_limits(arcus: Any, rh: Any, probes: PreflightProbes) -> PreflightCheck:
    try:
        arl = await probes.arcus_rate_limit() if probes.arcus_rate_limit is not None else await arcus.rate_limit()
        rrl = await probes.rh_account_limits() if probes.rh_account_limits is not None else await rh.account_limits()
    except Exception as exc:  # noqa: BLE001
        return PreflightCheck("rate_limit", FAIL, f"rate limit query failed: {exc}")
    order_rem = _arcus_pool_remaining(arl, "order")
    cancel_rem = _arcus_pool_remaining(arl, "cancel")
    raw_quota = rrl.get("volume_quota_remaining")
    rh_quota = float(raw_quota) if raw_quota not in (None, "") else 0.0
    detail = f"arcus order_rem={order_rem} cancel_rem={cancel_rem}; rh tier={rrl.get('user_tier')} quota={rh_quota:g}"
    if order_rem < MIN_ARCUS_ORDER_POOL or cancel_rem < MIN_ARCUS_CANCEL_POOL or rh_quota <= 0:
        return PreflightCheck("rate_limit", FAIL, detail)
    if cancel_rem < WARN_ARCUS_CANCEL_POOL:
        return PreflightCheck("rate_limit", WARN, f"{detail} (cancel pool low)")
    return PreflightCheck("rate_limit", PASS, detail)


async def _check_capital_margin(
    cfg: Mapping[str, Any],
    arcus: Any,
    rh: Any,
    strict_ops: bool,
    probes: PreflightProbes,
    cached_imf: Optional[float],
) -> PreflightCheck:
    try:
        a_eq = await probes.arcus_equity() if probes.arcus_equity is not None else await arcus.equity()
        r_eq = await probes.rh_equity() if probes.rh_equity is not None else await rh.equity()
        a_mr = await arcus.margin_ratio()
        r_mr = await rh.margin_ratio()
        if probes.rh_imf is not None:
            imf, _ = await probes.rh_imf()
        elif cached_imf is not None:
            imf = cached_imf
        else:
            imf, _ = await rh.market_imf()
    except Exception as exc:  # noqa: BLE001
        return PreflightCheck("capital_and_margin", FAIL, f"account/margin probe failed: {exc}")

    side_usd = float(cfg["capital"]["side_usd"])
    pos_cap_usd = float(cfg["quote"]["pos_cap_usd"])
    camp_lim = float(cfg["risk"]["campaign_loss_limit_usd"])
    margin_l2 = float(cfg["risk"]["margin_l2"])
    floor_usd = max(2.0 * max(float(cfg["sim"]["min_notional_usd"]), float(cfg["sim_hedge"]["min_notional_usd"])),
                    side_usd - camp_lim)
    full_pos_margin = (pos_cap_usd * imf) / side_usd if side_usd > 0 else float("inf")
    lev = (1.0 / imf) if imf > 0 else 0.0

    fails: List[str] = []
    warns: List[str] = []
    labels: List[str] = []
    for name, eq, mr in (("arcus", a_eq, a_mr), ("rh", r_eq, r_mr)):
        if eq is None or eq[0] <= 0:
            fails.append(f"{name} account unfunded/unreadable")
            labels.append(f"{name}=unfunded")
        else:
            labels.append(f"{name}=${eq[0]:.2f}(free ${eq[1]:.2f},used {mr:.1%})")
            if eq[0] < side_usd * 0.95:
                if strict_ops or eq[0] < floor_usd:
                    fails.append(f"{name} equity ${eq[0]:.2f} < ${side_usd * 0.95 if strict_ops else floor_usd:.2f}")
                else:
                    warns.append(f"{name} equity ${eq[0]:.2f} below initial ${side_usd:.0f}")
        if mr >= margin_l2:
            fails.append(f"{name} margin_ratio {mr:.1%} >= {margin_l2:.0%}")
    if full_pos_margin > MAX_FULL_POS_MARGIN_FRAC + 1e-9:
        fails.append(
            f"rh SPY IMF={imf:.1%} ({lev:.1f}x) -> full pos_cap uses {full_pos_margin:.1%} > 40% (raise leverage >= 5x)"
        )

    summary = f"{labels[0]}; {labels[1]} imf={imf:.1%}({lev:.1f}x, full_pos={full_pos_margin:.1%})"
    if fails:
        return PreflightCheck("capital_and_margin", FAIL, f"{summary}; {'; '.join(fails)}")
    if warns:
        return PreflightCheck("capital_and_margin", WARN, f"{summary}; {'; '.join(warns)}")
    return PreflightCheck("capital_and_margin", PASS, summary)


async def _check_telegram(
    strict_ops: bool,
    ping_telegram: bool,
    alert: Alert,
    probes: PreflightProbes,
) -> PreflightCheck:
    configured = (probes.telegram_configured if probes.telegram_configured is not None
                  else bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID")))
    if not configured:
        return PreflightCheck(
            "telegram", FAIL if strict_ops else WARN,
            "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID unset",
        )
    if ping_telegram:
        try:
            if probes.ping_telegram is not None:
                await probes.ping_telegram()
            elif alert is not None:
                await alert("[preflight] spy-maker Telegram alert test OK")
            else:
                return PreflightCheck("telegram", FAIL, "telegram ping requested without sender")
        except Exception as exc:  # noqa: BLE001
            return PreflightCheck("telegram", FAIL, f"telegram ping failed: {exc}")
        return PreflightCheck("telegram", PASS, "configured and test alert sent")
    return PreflightCheck("telegram", PASS, "configured (use --ping-telegram to send a test)")


async def preflight_spy(
    cfg: Mapping[str, Any],
    cfg_hash: str,
    arcus: Venue,
    rh: Venue,
    *,
    corporate: Optional[CorporateWatch] = None,
    ledger: Optional[Ledger] = None,
    ack_risk: bool = False,
    strict_ops: bool = True,
    ping_telegram: bool = False,
    alert: Alert = None,
    book_timeout: float = 15.0,
    clock: Callable[[], float] = time.time,
    probes: Optional[PreflightProbes] = None,
) -> PreflightReport:
    """Run all SPY go-live preflight checks without placing any trade orders."""
    p = probes or PreflightProbes()
    commit = git_commit()
    admission_check, cached_imf = await _check_admission(cfg, arcus, rh, corporate, p, clock)
    checks: Tuple[PreflightCheck, ...] = (
        _check_config_meta(cfg, cfg_hash, commit),
        admission_check,
        _check_coverage_gate(cfg, strict_ops, p, clock),
        await _check_clock(arcus, rh, cfg["maker"]["market"], p),
        _check_ledger_gate(cfg, ledger, ack_risk, check_latch=strict_ops),
        await _check_books_fresh(cfg, arcus, rh, book_timeout, clock),
        await _check_deadman(arcus, strict_ops, p),
        await _check_rate_limits(arcus, rh, p),
        await _check_capital_margin(cfg, arcus, rh, strict_ops, p, cached_imf),
        await _check_telegram(strict_ops, ping_telegram, alert, p),
    )
    return PreflightReport(
        mode="strict_ops" if strict_ops else "daemon_startup",
        config_hash=cfg_hash,
        commit=commit,
        checks=checks,
    )


def render_preflight(report: PreflightReport) -> str:
    lines = [
        f"spy preflight ({report.mode}) config_hash={report.config_hash[:12]} commit={report.commit[:12]}"
    ]
    for c in report.checks:
        lines.append(f"  {c.status:<4} {c.name:<20} {c.detail}")
    failed = sum(1 for c in report.checks if c.status == FAIL)
    warned = sum(1 for c in report.checks if c.status == WARN)
    lines.append(f"  {len(report.checks)} checks: {failed} failed, {warned} warned -> "
                 f"{'PASS' if report.ok else 'FAIL'}")
    return "\n".join(lines)


def build_spy_core(
    cfg: Dict[str, Any],
    arcus: Venue,
    rh: Venue,
    ledger: Ledger,
    *,
    corporate: Optional[CorporateWatch] = None,
    clock: Callable[[], float] = time.time,
    alert: Alert = None,
) -> Core:
    """Wrap Arcus and RH in their rate budgets and build the SPY Core."""
    limit = cfg["rate_limit"]
    passive = RateLimitedVenue(arcus, limit["arcus_per_sec"], limit["pause_sec"],
                               _log_rate_limit, max_retries=LIMIT_RETRIES)
    hedge = RateLimitedVenue(rh, limit["rh_per_sec"], limit["pause_sec"],
                             _log_rate_limit, max_retries=LIMIT_RETRIES)
    corp = corporate
    if corp is None and hasattr(arcus, "corporate_actions") and hasattr(rh, "market_status"):
        corp = spy_corporate_watch(cfg, getattr(arcus, "corporate_actions"), getattr(rh, "market_status"))
    return Core(
        passive, hedge, ledger, cfg, clock=clock, alert=alert,
        decider=decide_spy, order_chain=True,
        boost_window=spy_boost_window(cfg),
        loss_period="taipei_daily",
        campaign_id=cfg["maker"]["instance"],
        reduce_only_mode=True,
        corporate=corp,
    )


def _summarize_taipei_day(ledger: Ledger, day: dt.date, market: str) -> str:
    """Aggregate L1 / REDUCE_ONLY risk_level events for one Taipei calendar day."""
    start = dt.datetime.combine(day, dt.time(0, 0), TAIPEI).timestamp()
    end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0, 0), TAIPEI).timestamp()
    counts: Dict[Tuple[str, str], int] = {}
    peaks: Dict[Tuple[str, str], float] = {}
    for e in ledger.events("risk_level"):
        ts = float(e["ts"])
        if not (start <= ts < end) or not e.get("active"):
            continue
        if e.get("market") not in (None, market):
            continue
        lvl = str(e.get("level") or "")
        if lvl not in (NAMES[REDUCE_ONLY], NAMES[L1]):
            continue
        key = (lvl, str(e.get("trigger") or ""))
        counts[key] = counts.get(key, 0) + 1
        if e.get("value") is not None:
            val = float(e["value"])
            peaks[key] = val if key not in peaks else max(peaks[key], val)
    if not counts:
        return f"[daily-summary] {day.isoformat()} Asia/Taipei {market}: 0 REDUCE_ONLY/L1 triggers"
    items = ", ".join(
        f"{lvl}:{trig}={cnt}" + (f"(max={peaks[(lvl, trig)]:g})" if (lvl, trig) in peaks else "")
        for (lvl, trig), cnt in sorted(counts.items())
    )
    return f"[daily-summary] {day.isoformat()} Asia/Taipei {market}: {items}"


def _emit_taipei_day_summary(ledger: Ledger, day: dt.date, market: str, ts: float) -> None:
    if any(e.get("day") == day.isoformat() and e.get("market") in (None, market)
           for e in ledger.events("daily_summary")):
        return
    log.info(_summarize_taipei_day(ledger, day, market))
    ledger.append("daily_summary", ts=ts, market=market, day=day.isoformat())


async def _log_monitor(
    core: Core,
    cfg: Mapping[str, Any],
    now: float,
    arcus_rl: Optional[Callable[[], Awaitable[Mapping[str, Any]]]] = None,
    rh_rl: Optional[Callable[[], Awaitable[Mapping[str, Any]]]] = None,
) -> None:
    market, hmarket = core.market, core.hedger.market
    abk, hbk = core.venue.book(market), core.hedge_venue.book(hmarket)
    a_age = (now - abk.alive_ts) if abk.alive_ts else float("inf")
    h_age = (now - hbk.alive_ts) if hbk.alive_ts else float("inf")
    bv = core.batch_view
    batch_txt = f"{bv.batch_id}:{bv.side}:{bv.signed_base_qty:g}" if bv and bv.batch_id else "flat"
    cov = check_coverage(cfg["replay"]["depth_csv"], gap_min=5, max_age_min=10, now=now)
    cov_txt = "none" if cov.age_min is None else f"{cov.age_min:.1f}m(gaps={len(cov.gaps)})"
    if not cov.ok:
        log.warning("[monitor] depth sampler stale/missing (%s): %s", cfg["replay"]["depth_csv"], cov_txt)
    rl_txt = ""
    if arcus_rl is not None:
        try:
            rl = await arcus_rl()
            rl_txt = f" arcus_rl={_arcus_pool_remaining(rl, 'order')}/{_arcus_pool_remaining(rl, 'cancel')}"
        except Exception as exc:  # noqa: BLE001
            rl_txt = f" arcus_rl=err({exc})"
    if rh_rl is not None:
        try:
            rrl = await rh_rl()
            rl_txt += f" rh_quota={rrl.get('volume_quota_remaining')}"
        except Exception as exc:  # noqa: BLE001
            rl_txt += f" rh_quota=err({exc})"
    active = ",".join(t for t, _ in core.gate.active()) or "none"
    log.info(
        "[monitor] %s level=%s triggers=%s batch=%s books=arcus:%.1fs/rh:%.1fs "
        "down=arcus:%s/rh:%s sampler=%s%s",
        market, NAMES[core.gate.level], active, batch_txt, a_age, h_age,
        core.venue.disconnected_at() is not None, core.hedge_venue.disconnected_at() is not None,
        cov_txt, rl_txt,
    )


async def run_spy_loop(
    core: Core,
    *,
    stop: asyncio.Event,
    wake: asyncio.Event,
    notifier: SdNotifier,
    cfg: Mapping[str, Any],
    arcus_rl: Optional[Callable[[], Awaitable[Mapping[str, Any]]]] = None,
    rh_rl: Optional[Callable[[], Awaitable[Mapping[str, Any]]]] = None,
    clock: Callable[[], float] = time.time,
    tick_sec: float = TICK_SEC,
    monitor_interval_sec: float = MONITOR_INTERVAL_SEC,
    max_steps: Optional[int] = None,
    on_step_error: Optional[Callable[[int, Exception], Awaitable[None]]] = None,
) -> int:
    """Drive `Core.step()` on pushes and 1s ticks with watchdog, monitoring, and Taipei daily summary."""
    steps = errors = 0
    last_monitor: Optional[float] = None
    start_now = clock()
    last_day = dt.datetime.fromtimestamp(start_now, TAIPEI).date()
    day_start_ts = dt.datetime.combine(last_day, dt.time(0, 0), TAIPEI).timestamp()
    if any(float(e["ts"]) < day_start_ts for e in core.ledger.events("risk_level")):
        _emit_taipei_day_summary(core.ledger, last_day - dt.timedelta(days=1), core.market, start_now)
    while not stop.is_set():
        wake.clear()
        notifier.notify("WATCHDOG=1")
        steps += 1
        try:
            await core.step()
            errors = 0
        except Exception as exc:  # noqa: BLE001
            errors += 1
            log.exception("step failed (%d in a row)", errors)
            if on_step_error is not None:
                await on_step_error(errors, exc)
        now = clock()
        today = dt.datetime.fromtimestamp(now, TAIPEI).date()
        if today > last_day:
            _emit_taipei_day_summary(core.ledger, last_day, core.market, now)
            last_day = today
        if last_monitor is None or now - last_monitor >= monitor_interval_sec:
            last_monitor = now
            await _log_monitor(core, cfg, now, arcus_rl=arcus_rl, rh_rl=rh_rl)
        if max_steps is not None and steps >= max_steps:
            return steps
        try:
            await asyncio.wait_for(wake.wait(), timeout=tick_sec)
        except asyncio.TimeoutError:
            pass
    return steps


async def run_spy_process(
    cfg: Dict[str, Any],
    cfg_hash: str,
    arcus: Venue,
    rh: Venue,
    *,
    stop: Optional[asyncio.Event] = None,
    wake: Optional[asyncio.Event] = None,
    corporate: Optional[CorporateWatch] = None,
    ack_risk: bool = False,
    alert: Alert = None,
    clock: Callable[[], float] = time.time,
    tick_sec: float = TICK_SEC,
    monitor_interval_sec: float = MONITOR_INTERVAL_SEC,
    max_steps: Optional[int] = None,
    ledger: Optional[Ledger] = None,
    notifier: Optional[SdNotifier] = None,
    probes: Optional[PreflightProbes] = None,
    book_timeout: float = 15.0,
) -> int:
    """Run startup seven-step sequence, daemon preflight, and live SPY loop."""
    now = clock()
    instance, market = cfg["maker"]["instance"], cfg["maker"]["market"]
    if ledger is None and Path(cfg["maker"]["ledger"]).name in REPLAY_LEDGER_NAMES:
        msg = f"maker.ledger points at replay db ({cfg['maker']['ledger']})"
        log.error("preflight failed: %s", msg)
        await _alert_or_log(alert, f"[preflight] {instance} {market}: {msg}")
        return 3
    owned = ledger is None
    if owned and cfg["maker"]["ledger"] != ":memory:":
        Path(cfg["maker"]["ledger"]).parent.mkdir(parents=True, exist_ok=True)
    ledger = ledger or Ledger(cfg["maker"]["ledger"])
    record_run(ledger, now, cfg, cfg_hash)
    core = build_spy_core(cfg, arcus, rh, ledger, corporate=corporate, clock=clock, alert=alert)
    stop = stop or asyncio.Event()
    wake = wake or asyncio.Event()
    sd = notifier or SdNotifier()
    arcus.subscribe_fills(lambda _fill: wake.set())
    tasks = list(arcus.start_tasks(stop, wake.set)) + list(rh.start_tasks(stop, wake.set))
    rl_probe = (probes.arcus_rate_limit if probes and probes.arcus_rate_limit is not None
                else getattr(arcus, "rate_limit", None))
    rh_rl_probe = (probes.rh_account_limits if probes and probes.rh_account_limits is not None
                   else getattr(rh, "account_limits", None))

    async def on_step_error(count: int, exc: Exception) -> None:
        if count == 1 or count % 10 == 0:
            await _alert_or_log(alert, f"[step] {instance} {market}: {count} consecutive step "
                                       f"failure(s): {exc}")
        if count == STEP_ERRORS_BEFORE_CANCEL:
            await _cancel_all(arcus, market, ledger, clock, reason="step_errors")

    try:
        rep = await preflight_spy(
            cfg, cfg_hash, arcus, rh,
            corporate=core.corporate, ledger=ledger, ack_risk=ack_risk,
            strict_ops=False, alert=alert,
            book_timeout=book_timeout if tasks else 0.0,
            clock=clock, probes=probes,
        )
        log.info("%s", render_preflight(rep))
        if not rep.ok:
            failed = "; ".join(f"{c.name}: {c.detail}" for c in rep.checks if c.status == FAIL)
            await _alert_or_log(alert, f"[preflight] {instance} {market}: {failed}")
            return 3
        try:
            await core.start(ack_risk=ack_risk)
        except StartupError as exc:
            log.error("startup refused: %s", exc)
            await _alert_or_log(alert, f"[startup] {instance} {market}: {exc}")
            return 2
        sd.notify("READY=1")
        steps = await run_spy_loop(
            core, stop=stop, wake=wake, notifier=sd, cfg=cfg,
            arcus_rl=rl_probe, rh_rl=rh_rl_probe,
            clock=clock, tick_sec=tick_sec, monitor_interval_sec=monitor_interval_sec,
            max_steps=max_steps, on_step_error=on_step_error,
        )
        log.info("stopped after %d step(s)", steps)
        return 0
    finally:
        sd.notify("STOPPING=1")
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await _cancel_all(arcus, market, ledger, clock, reason="shutdown")
        if owned:
            ledger.close()


def _install_signal_handlers(stop: asyncio.Event, wake: asyncio.Event) -> None:
    def _stopped() -> None:
        stop.set()
        wake.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            asyncio.get_running_loop().add_signal_handler(sig, _stopped)


async def _probe_arcus_status(arcus: Optional[Any], market: str, init_error: Optional[str]) -> Dict[str, Any]:
    snap: Dict[str, Any] = {
        "ok": False, "market": market, "equity": None, "free_collateral": None,
        "margin_ratio": None, "position": None, "open_order_count": None,
        "order_pool_rem": None, "cancel_pool_rem": None,
        "fee_tier_level": None, "fee_discount_ppm": None, "error": init_error,
    }
    if arcus is None:
        snap["error"] = init_error or "Arcus venue unavailable"
        return snap
    try:
        eq = await arcus.equity()
        snap["margin_ratio"] = await arcus.margin_ratio()
        snap["position"] = await arcus.position(market)
        if eq is not None:
            snap["equity"], snap["free_collateral"] = eq
        if hasattr(arcus, "rest"):
            oo = await arcus.rest.get_open_orders(market)
            snap["open_order_count"] = len(oo.get("orders") or [])
            if hasattr(arcus.rest, "_request") and hasattr(arcus.rest, "creds"):
                try:
                    st_code, stats = await arcus.rest._request(
                        "GET",
                        f"/v1/account/stats?address={arcus.rest.creds.address}&include=feeTier",
                        allow_404=True,
                    )
                    if st_code == 200 and isinstance(stats, Mapping):
                        tier = stats.get("tradingFeeTier") or {}
                        snap["fee_tier_level"] = tier.get("level")
                        snap["fee_discount_ppm"] = tier.get("feeDiscountPpm")
                except Exception:  # noqa: BLE001
                    pass
        if hasattr(arcus, "rate_limit"):
            rl = await arcus.rate_limit()
            snap["order_pool_rem"] = _arcus_pool_remaining(rl, "order")
            snap["cancel_pool_rem"] = _arcus_pool_remaining(rl, "cancel")
        snap["ok"] = eq is not None
        if eq is None:
            snap["error"] = "Arcus account unreadable or uninitialized"
    except Exception as exc:  # noqa: BLE001
        snap["error"] = str(exc)
    return snap


async def _probe_rh_status(rh: Optional[Any], hmarket: str, init_error: Optional[str]) -> Dict[str, Any]:
    snap: Dict[str, Any] = {
        "ok": False, "market": hmarket, "equity": None, "free_collateral": None,
        "margin_ratio": None, "position": None, "imf": None, "leverage": None,
        "open_order_count": None, "user_tier": None, "volume_quota_remaining": None,
        "error": init_error,
    }
    if rh is None:
        snap["error"] = init_error or "Lighter RH venue unavailable"
        return snap
    try:
        eq = await rh.equity()
        snap["margin_ratio"] = await rh.margin_ratio()
        snap["position"] = await rh.position(hmarket)
        if eq is not None:
            snap["equity"], snap["free_collateral"] = eq
        if hasattr(rh, "market_imf"):
            imf, _ = await rh.market_imf()
            snap["imf"] = imf
            snap["leverage"] = (1.0 / imf) if imf > 0 else None
        if hasattr(rh, "account_limits"):
            rrl = await rh.account_limits()
            snap["user_tier"] = rrl.get("user_tier")
            snap["volume_quota_remaining"] = rrl.get("volume_quota_remaining")
        if hasattr(rh, "_get_auth") and hasattr(rh, "_account_index") and hasattr(rh, "base"):
            ao = await rh._get_auth(
                "/api/v1/accountActiveOrders",
                {"account_index": rh._account_index, "market_id": rh.base.market_id},
            )
            snap["open_order_count"] = len(ao.get("orders") or [])
        snap["ok"] = eq is not None
        if eq is None:
            snap["error"] = "Lighter RH account unreadable or uninitialized"
    except Exception as exc:  # noqa: BLE001
        snap["error"] = str(exc)
    return snap


def _probe_ledger_status(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    path_str = str(cfg["maker"]["ledger"])
    market, hmarket = cfg["maker"]["market"], cfg["hedge"]["market"]
    if path_str == ":memory:" or not Path(path_str).exists():
        return {"path": path_str, "exists": False, "latched": [], "arcus_inv": 0.0, "rh_inv": 0.0, "open_batches": []}
    led = Ledger(path_str)
    try:
        events = led.events()
        arcus_venues = sorted({str(e["venue"]) for e in events if e.get("market") == market and e.get("venue")}) or ["arcus"]
        rh_venues = sorted({str(e["venue"]) for e in events if e.get("market") == hmarket and e.get("venue")}) or ["lighter-rh"]
        batches = [led.open_batch(market, v) for v in arcus_venues]
        open_batches = [b for b in batches if b.get("side") is not None]
        return {
            "path": path_str,
            "exists": True,
            "latched": [{"level": e.get("level"), "trigger": e.get("trigger")} for e in latched_risk(led)],
            "arcus_inv": sum(led.inventory(market, v) for v in arcus_venues),
            "rh_inv": sum(led.inventory(hmarket, v) for v in rh_venues),
            "open_batches": open_batches,
        }
    finally:
        led.close()


async def collect_spy_status(
    cfg: Mapping[str, Any],
    arcus: Optional[Any],
    rh: Optional[Any],
    *,
    arcus_init_error: Optional[str] = None,
    rh_init_error: Optional[str] = None,
) -> Dict[str, Any]:
    """Collect a one-shot read-only snapshot across Arcus, Lighter RH, and the local ledger."""
    market, hmarket = cfg["maker"]["market"], cfg["hedge"]["market"]
    arcus_snap, rh_snap = await asyncio.gather(
        _probe_arcus_status(arcus, market, arcus_init_error),
        _probe_rh_status(rh, hmarket, rh_init_error),
    )
    ledger_snap = _probe_ledger_status(cfg)
    return {
        "ok": bool(arcus_snap["ok"] and rh_snap["ok"]),
        "arcus": arcus_snap,
        "rh": rh_snap,
        "ledger": ledger_snap,
    }


def render_spy_status(snap: Mapping[str, Any]) -> str:
    """Format the read-only two-venue + ledger status summary."""
    a, r, led = snap["arcus"], snap["rh"], snap["ledger"]
    lines = [f"[status] ok={snap['ok']}"]
    if a["ok"]:
        lines.append(
            f"  arcus({a['market']}): eq=${a['equity']:.2f} free=${a['free_collateral']:.2f} "
            f"mr={a['margin_ratio']:.1%} pos={a['position']:g} open_orders={a['open_order_count']} "
            f"rl={a['order_pool_rem']}/{a['cancel_pool_rem']} "
            f"fee_tier={a['fee_tier_level']}(disc_ppm={a['fee_discount_ppm']})"
        )
    else:
        lines.append(f"  arcus({a['market']}): ERROR {a['error']}")
    if r["ok"]:
        imf_txt = f"{r['imf']:.1%}({r['leverage']:.1f}x)" if r.get("imf") and r.get("leverage") else "n/a"
        lines.append(
            f"  rh({r['market']}): eq=${r['equity']:.2f} free=${r['free_collateral']:.2f} "
            f"mr={r['margin_ratio']:.1%} pos={r['position']:g} imf={imf_txt} "
            f"open_orders={r['open_order_count']} tier={r['user_tier']} quota={r['volume_quota_remaining']}"
        )
    else:
        lines.append(f"  rh({r['market']}): ERROR {r['error']}")
    if led["exists"]:
        latched = ", ".join(f"{e['level']}:{e['trigger']}" for e in led["latched"]) or "none"
        lines.append(
            f"  ledger({led['path']}): arcus_inv={led['arcus_inv']:g} rh_inv={led['rh_inv']:g} "
            f"open_batches={len(led['open_batches'])} latched={latched}"
        )
    else:
        lines.append(f"  ledger({led['path']}): missing (not created yet)")
    return "\n".join(lines)


def _write_json_out(path_str: Optional[str], payload: Mapping[str, Any]) -> None:
    if not path_str:
        return
    out_path = Path(path_str)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2))


async def _run_find_telegram_cli(args: argparse.Namespace) -> int:
    async with aiohttp.ClientSession() as session:
        try:
            info = await discover_telegram_chats(session)
        except Exception as exc:  # noqa: BLE001
            log.error("telegram discovery failed: %s", exc)
            _write_json_out(args.json_out, {"ok": False, "error": str(exc), "chats": []})
            return 1
    print(render_telegram_discovery(info))
    _write_json_out(args.json_out, {"ok": bool(info["chats"]), **info})
    return 0 if info["chats"] else 1


async def _try_load_arcus(
    cfg: Mapping[str, Any], session: aiohttp.ClientSession,
) -> Tuple[Optional[ArcusVenue], Optional[str]]:
    try:
        arcus = ArcusVenue.from_env(cfg["maker"]["market"], session, testnet=False)
        await arcus.load()
        return arcus, None
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)


async def _try_load_rh(
    cfg: Mapping[str, Any], session: aiohttp.ClientSession,
) -> Tuple[Optional[LighterHedgeVenue], Optional[str]]:
    rh: Optional[LighterHedgeVenue] = None
    try:
        rh = LighterHedgeVenue.from_rh_env(session, cfg["hedge"]["market"])
        await rh.load()
        rh.init_signer()
        return rh, None
    except Exception as exc:  # noqa: BLE001
        if rh is not None:
            await rh.close()
        return None, str(exc)


async def _run_status_cli(cfg: Mapping[str, Any], args: argparse.Namespace) -> int:
    async with aiohttp.ClientSession() as session:
        arcus, arcus_err = await _try_load_arcus(cfg, session)
        rh, rh_err = await _try_load_rh(cfg, session)
        try:
            snap = await collect_spy_status(
                cfg, arcus, rh, arcus_init_error=arcus_err, rh_init_error=rh_err,
            )
        finally:
            if rh is not None:
                await rh.close()
    print(render_spy_status(snap))
    _write_json_out(args.json_out, snap)
    return 0 if snap["ok"] else 1


async def _run_preflight_cli(
    cfg: Dict[str, Any],
    cfg_hash: str,
    arcus: ArcusVenue,
    rh: LighterHedgeVenue,
    args: argparse.Namespace,
    session: aiohttp.ClientSession,
) -> int:
    stop = asyncio.Event()
    tasks = list(arcus.start_tasks(stop)) + list(rh.start_tasks(stop))
    try:
        corp = spy_corporate_watch(cfg, arcus.corporate_actions, rh.market_status)
        alert = telegram_from_env(session)
        rep = await preflight_spy(
            cfg, cfg_hash, arcus, rh,
            corporate=corp, ack_risk=args.ack_risk, strict_ops=True,
            ping_telegram=args.ping_telegram, alert=alert, book_timeout=15.0,
        )
        print(render_preflight(rep))
        if args.json_out:
            _write_json_out(args.json_out, {"ok": rep.ok, **asdict(rep)})
        return 0 if rep.ok else 1
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default="live/config-spy.yaml")
    parser.add_argument("--preflight", action="store_true",
                        help="run one-shot go-live preflight checks and exit 0/1")
    parser.add_argument("--status", action="store_true",
                        help="print read-only Arcus/RH balances, positions, open orders, and ledger state")
    parser.add_argument("--find-telegram-chat", action="store_true",
                        help="query Telegram bot updates once (short timeout) to discover TELEGRAM_CHAT_ID")
    parser.add_argument("--json", dest="json_out", metavar="FILE",
                        help="write JSON report (--preflight / --status / --find-telegram-chat)")
    parser.add_argument("--ping-telegram", action="store_true",
                        help="send a live test message to Telegram during --preflight")
    parser.add_argument("--ack-risk", action="store_true",
                        help="clear a latched L2 / L3 / HALT after human review")
    parser.add_argument("--max-steps", type=int, help="stop after N steps (smoke test)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    load_dotenv()
    logging.basicConfig(level=args.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.find_telegram_chat:
        return asyncio.run(_run_find_telegram_cli(args))
    cfg, cfg_hash = load_spy_config(args.config)
    if args.status:
        return asyncio.run(_run_status_cli(cfg, args))
    if Path(cfg["maker"]["ledger"]).name in REPLAY_LEDGER_NAMES:
        raise SystemExit(
            f"maker.ledger points at the replay ledger ({cfg['maker']['ledger']}); "
            f"use live/config-spy.yaml with its own live ledger"
        )

    async def go() -> int:
        async with aiohttp.ClientSession() as session:
            arcus, arcus_err = await _try_load_arcus(cfg, session)
            if arcus is None:
                log.error("passive venue unusable: %s", arcus_err)
                return 1 if args.preflight else 3
            rh, rh_err = await _try_load_rh(cfg, session)
            if rh is None:
                log.error("hedge venue unusable: %s", rh_err)
                return 1 if args.preflight else 3
            try:
                if args.preflight:
                    return await _run_preflight_cli(cfg, cfg_hash, arcus, rh, args, session)
                stop, wake = asyncio.Event(), asyncio.Event()
                _install_signal_handlers(stop, wake)
                return await run_spy_process(
                    cfg, cfg_hash, arcus, rh, stop=stop, wake=wake,
                    ack_risk=args.ack_risk, alert=telegram_from_env(session),
                    max_steps=args.max_steps,
                )
            finally:
                await rh.close()

    return asyncio.run(go())


if __name__ == "__main__":
    raise SystemExit(main())
