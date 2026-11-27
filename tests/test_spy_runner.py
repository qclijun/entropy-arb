"""Tests for SPY preflight gate and live daemon runner (ticket 11)."""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import socket
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from spy_depth_sampler import CoverageStats  # noqa: E402
from entropy_arb.maker import spy_runner  # noqa: E402
from entropy_arb.maker.config import load_spy_config  # noqa: E402
from entropy_arb.maker.core import latched_risk  # noqa: E402
from entropy_arb.maker.corporate import CorporateWatch  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.ratelimit import RateLimitedVenue  # noqa: E402
from entropy_arb.maker.sim import SimVenue  # noqa: E402
from entropy_arb.maker.venue import Fill, MarketMeta  # noqa: E402
from entropy_arb.maker.venue_arcus import ArcusCredentials, ArcusRest, ArcusVenue, derive_ed25519_public_hex  # noqa: E402
from entropy_arb.maker.venue_lighter import LighterHedgeVenue  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
TAIPEI = ZoneInfo("Asia/Taipei")
MARKET, HEDGE = "SPY-USD", "SPY"


def _live_like_cfg(tmp_path: Path, **overrides: Any) -> tuple[Dict[str, Any], str]:
    cfg, cfg_hash = load_spy_config(str(ROOT / "spy-maker.example.yaml"))
    cfg["maker"]["ledger"] = str(tmp_path / "spy-live.db")
    cfg["replay"]["depth_csv"] = str(tmp_path / "spy-depth.csv")
    cfg["quote"]["t_stale_book_sec"] = 5.0
    for k, v in overrides.items():
        cfg[k] = {**cfg[k], **v}
    return cfg, cfg_hash


def _sims(cfg: Dict[str, Any], now: float) -> tuple[SimVenue, SimVenue]:
    s, h = cfg["sim"], cfg["sim_hedge"]
    arcus = SimVenue({MARKET: MarketMeta(s["qty_step"], s["min_notional_usd"],
                                         s["price_tick"], s["min_qty"])}, name="arcus")
    arcus.set_top(MARKET, bid=700.0, ask=700.1, notional=1e6, ts=now)
    rh = SimVenue({HEDGE: MarketMeta(h["qty_step"], h["min_notional_usd"],
                                     h["price_tick"], h["min_qty"])}, name="lighter-rh")
    rh.set_top(HEDGE, bid=700.0, ask=700.1, notional=1e6, ts=now)
    return arcus, rh


def _good_probes(
    *,
    arcus_eq: Optional[tuple[float, float]] = (1000.0, 900.0),
    rh_eq: Optional[tuple[float, float]] = (1000.0, 900.0),
    imf: float = 0.20,
    rh_frozen: bool = False,
    ntp_ok: bool = True,
    skews: Optional[Dict[str, Optional[float]]] = None,
    coverage_ok: bool = True,
    telegram_ok: bool = True,
    deadman_log: Optional[List[str]] = None,
    ping_log: Optional[List[str]] = None,
    cancel_rem: int = 40000,
    rh_quota: str = "1000",
) -> spy_runner.PreflightProbes:
    async def arcus_meta():
        return {"marketId": 23, "marketDisplayName": "SPY-USD", "status": "ONLINE",
                "stepSize": "0.0000001", "minOrderSize": "0.001",
                "minOrderNotional": "5", "tickSize": "0.01"}

    async def rh_details():
        return {"symbol": "SPY", "market_id": 26, "status": "active",
                "is_frozen": rh_frozen, "multiplier": "1.000000000000000000",
                "default_initial_margin_fraction": 5000,
                "market_config": {"force_reduce_only": False}}

    async def arcus_rl():
        return {"order": {"used": 0, "cap": 20000, "nextAvailableMs": 0},
                "cancel": {"used": 40000 - cancel_rem, "cap": 40000, "nextAvailableMs": 0}}

    async def rh_rl():
        return {"user_tier": "standard", "volume_quota_remaining": rh_quota}

    async def get_arcus_eq():
        return arcus_eq

    async def get_rh_eq():
        return rh_eq

    async def get_rh_imf():
        return imf, await rh_details()

    async def do_deadman():
        if deadman_log is not None:
            deadman_log.extend(["arm", "disarm"])

    async def do_clock():
        return ntp_ok, (skews if skews is not None else {"arcus": 0.05, "rh": -0.08})

    def do_coverage(_path: str) -> CoverageStats:
        return CoverageStats(
            total_both=100 if coverage_ok else 0,
            by_session={"rth": 100 if coverage_ok else 0, "offhours": 0, "weekend": 0},
            gaps=[],
            first_ts=1000 if coverage_ok else None,
            last_ts=2000 if coverage_ok else None,
            age_min=1.0 if coverage_ok else None,
            ok=coverage_ok,
        )

    async def do_ping():
        if ping_log is not None:
            ping_log.append("ping")

    return spy_runner.PreflightProbes(
        arcus_meta=arcus_meta,
        rh_details=rh_details,
        arcus_rate_limit=arcus_rl,
        rh_account_limits=rh_rl,
        arcus_equity=get_arcus_eq,
        rh_equity=get_rh_eq,
        rh_imf=get_rh_imf,
        dead_man=do_deadman,
        clock_sync=do_clock,
        coverage=do_coverage,
        telegram_configured=telegram_ok,
        ping_telegram=do_ping,
    )


def test_preflight_spy_passes_when_all_gates_ready_and_triggers_deadman_and_ping(tmp_path):
    now = 1_795_000_000.0
    cfg, cfg_hash = _live_like_cfg(tmp_path)
    arcus, rh = _sims(cfg, now)
    dm_log: List[str] = []
    ping_log: List[str] = []
    probes = _good_probes(deadman_log=dm_log, ping_log=ping_log)

    report = asyncio.run(spy_runner.preflight_spy(
        cfg, cfg_hash, arcus, rh,
        corporate=CorporateWatch.static(),
        ping_telegram=True,
        strict_ops=True,
        clock=lambda: now,
        probes=probes,
    ))
    assert report.ok
    assert report.config_hash == cfg_hash
    assert dm_log == ["arm", "disarm"]
    assert ping_log == ["ping"]
    by_name = {c.name: c for c in report.checks}
    assert by_name["config_meta"].status == "WARN"  # boost_window unverified warns without failing
    assert by_name["admission"].status == "PASS"
    assert by_name["capital_and_margin"].status == "PASS"
    assert "config_hash" in spy_runner.render_preflight(report)


def test_preflight_spy_fails_on_leverage_funding_clock_ledger_and_telegram(tmp_path):
    now = 1_795_000_000.0
    cfg, cfg_hash = _live_like_cfg(tmp_path)
    arcus, rh = _sims(cfg, now)

    # 1. Default 50% RH IMF (2x leverage -> 100% margin at $2k pos_cap) MUST FAIL
    bad_lev = asyncio.run(spy_runner.preflight_spy(
        cfg, cfg_hash, arcus, rh, corporate=CorporateWatch.static(),
        strict_ops=True, clock=lambda: now, probes=_good_probes(imf=0.50),
    ))
    assert not bad_lev.ok
    assert dict((c.name, c.status) for c in bad_lev.checks)["capital_and_margin"] == "FAIL"

    # 2. Unfunded Arcus (equity=None) + missing Telegram + NTP unsynced MUST FAIL
    bad_all = asyncio.run(spy_runner.preflight_spy(
        cfg, cfg_hash, arcus, rh, corporate=CorporateWatch.static(),
        strict_ops=True, clock=lambda: now,
        probes=_good_probes(arcus_eq=None, telegram_ok=False, ntp_ok=False, skews={"arcus": 5.2, "rh": 0.1}),
    ))
    assert not bad_all.ok
    st = {c.name: c.status for c in bad_all.checks}
    assert st["capital_and_margin"] == "FAIL"
    assert st["telegram"] == "FAIL"
    assert st["clock_sync"] == "FAIL"

    # 3. Latched L2 in ledger without ack_risk MUST FAIL; with ack_risk=True PASSES
    led = Ledger(cfg["maker"]["ledger"])
    led.append("risk_level", ts=now, market=MARKET, trigger="margin", level="L2", active=True)
    led.close()
    latched = asyncio.run(spy_runner.preflight_spy(
        cfg, cfg_hash, arcus, rh, corporate=CorporateWatch.static(),
        strict_ops=True, ack_risk=False, clock=lambda: now, probes=_good_probes(),
    ))
    assert not latched.ok
    assert {c.name: c.status for c in latched.checks}["ledger"] == "FAIL"
    acked = asyncio.run(spy_runner.preflight_spy(
        cfg, cfg_hash, arcus, rh, corporate=CorporateWatch.static(),
        strict_ops=True, ack_risk=True, clock=lambda: now, probes=_good_probes(),
    ))
    assert acked.ok


def test_preflight_spy_rejects_replay_ledger_and_high_margin_ratio(tmp_path):
    now = 1_795_000_000.0
    cfg, cfg_hash = _live_like_cfg(tmp_path)
    cfg["maker"]["ledger"] = str(tmp_path / "spy-replay.db")
    arcus, rh = _sims(cfg, now)
    rh.margin = 0.65
    rep = asyncio.run(spy_runner.preflight_spy(
        cfg, cfg_hash, arcus, rh, corporate=CorporateWatch.static(),
        strict_ops=True, clock=lambda: now, probes=_good_probes(),
    ))
    st = {c.name: c.status for c in rep.checks}
    assert st["config_meta"] == "FAIL" and st["capital_and_margin"] == "FAIL"


def test_run_spy_process_wraps_rate_limits_notifies_systemd_and_cancels_on_exit(tmp_path, caplog):
    now = dt.datetime(2026, 11, 26, 23, 59, 50, tzinfo=TAIPEI).timestamp()
    cfg, cfg_hash = _live_like_cfg(tmp_path)
    arcus, rh = _sims(cfg, now)
    ledger = Ledger(":memory:")
    sock_name = f"spy_test_{uuid.uuid4().hex}"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.bind(f"\0{sock_name}")
    sock.settimeout(0.05)
    notifier = spy_runner.SdNotifier(f"@{sock_name}")
    try:
        core = spy_runner.build_spy_core(cfg, arcus, rh, ledger, corporate=CorporateWatch.static(),
                                         clock=lambda: now)
        assert isinstance(core.venue, RateLimitedVenue)
        assert isinstance(core.hedge_venue, RateLimitedVenue)
        assert core.venue.inner is arcus and core.hedge_venue.inner is rh

        fast_cfg = {**cfg, "rate_limit": {**cfg["rate_limit"], "arcus_per_sec": 1000.0, "rh_per_sec": 1000.0}}
        code = asyncio.run(spy_runner.run_spy_process(
            fast_cfg, cfg_hash, arcus, rh,
            corporate=CorporateWatch.static(),
            clock=lambda: now,
            tick_sec=0.01,
            max_steps=2,
            ledger=ledger,
            notifier=notifier,
            probes=_good_probes(),
        ))
        assert code == 0
        msgs = []
        while True:
            try:
                msgs.append(sock.recv(1024).decode())
            except TimeoutError:
                break
        assert "READY=1" in msgs
        assert "WATCHDOG=1" in msgs
        assert "STOPPING=1" in msgs
        assert any(e.get("reason") == "shutdown" for e in ledger.events("cancel_all"))
        assert ledger.events("run")
    finally:
        sock.close()


def test_run_spy_process_exit_codes_2_and_3_and_daily_summary(tmp_path, caplog):
    now = dt.datetime(2026, 11, 26, 23, 59, 50, tzinfo=TAIPEI).timestamp()
    cfg, cfg_hash = _live_like_cfg(tmp_path, rate_limit={"arcus_per_sec": 1000.0, "rh_per_sec": 1000.0})
    arcus, rh = _sims(cfg, now)

    # Exit code 2: startup reconcile mismatch
    bad_led = Ledger(":memory:")
    bad_led.book_fill("arcus", Fill("f1", "c1", MARKET, "buy", 700.0, 0.5, now))
    alerts2: List[str] = []

    async def cap_alert(msg: str) -> None:
        alerts2.append(msg)

    code2 = asyncio.run(spy_runner.run_spy_process(
        cfg, cfg_hash, arcus, rh, corporate=CorporateWatch.static(),
        alert=cap_alert, clock=lambda: now, tick_sec=0.01, max_steps=1,
        ledger=bad_led, probes=_good_probes(),
    ))
    assert code2 == 2 and any("[startup]" in a for a in alerts2)

    # Exit code 3: preflight failure (e.g. RH leverage not raised -> imf=0.50)
    alerts3: List[str] = []

    async def cap_alert3(msg: str) -> None:
        alerts3.append(msg)

    code3 = asyncio.run(spy_runner.run_spy_process(
        cfg, cfg_hash, arcus, rh, corporate=CorporateWatch.static(),
        alert=cap_alert3, clock=lambda: now, tick_sec=0.01, max_steps=1,
        ledger=Ledger(":memory:"), probes=_good_probes(imf=0.50),
    ))
    assert code3 == 3 and any("[preflight]" in a for a in alerts3)

    # Taipei midnight rollover emits [daily-summary] for L1/REDUCE_ONLY without Telegram alert
    led_day = Ledger(":memory:")
    led_day.append("risk_level", ts=now - 120, market=MARKET, trigger="vol", level="REDUCE_ONLY",
                   active=True, value=30.0, threshold=24.0)
    led_day.append("risk_level", ts=now - 60, market=MARKET, trigger="stale_book", level="L1",
                   active=True, value=8.0, threshold=5.0)
    step_t = [now]
    orig_step = None

    async def fake_run():
        core = spy_runner.build_spy_core(cfg, arcus, rh, led_day, corporate=CorporateWatch.static(),
                                         clock=lambda: step_t[0])
        await core.start()
        nonlocal orig_step
        orig_step = core.step

        async def adv_step():
            arcus.now = rh.now = step_t[0]
            arcus.set_top(MARKET, bid=700.0, ask=700.1, notional=1e6, ts=step_t[0])
            rh.set_top(HEDGE, bid=700.0, ask=700.1, notional=1e6, ts=step_t[0])
            await orig_step()
            step_t[0] += 20.0  # crosses 00:00:00 Asia/Taipei on step 2

        core.step = adv_step  # type: ignore[method-assign]
        with caplog.at_level("INFO", logger="spy.runner"):
            await spy_runner.run_spy_loop(
                core, stop=asyncio.Event(), wake=asyncio.Event(),
                notifier=spy_runner.SdNotifier(""), cfg=cfg,
                clock=lambda: step_t[0], tick_sec=0.01, monitor_interval_sec=0.0, max_steps=2,
            )

    asyncio.run(fake_run())
    assert any("[daily-summary]" in r.message and "vol" in r.message and "stale_book" in r.message
               for r in caplog.records)
    assert any("[monitor]" in r.message for r in caplog.records)


def test_run_spy_loop_monitors_active_batch_and_cancels_after_step_errors(tmp_path, caplog):
    now = 1_795_000_000.0
    cfg, _ = _live_like_cfg(
        tmp_path,
        rate_limit={"arcus_per_sec": 1000.0, "rh_per_sec": 1000.0},
        boost_window={
            "verified": True,
            "source": "test",
            "verified_at": "2026-11-26",
            "sessions": [{"tz": "UTC", "start": "00:00", "end": "24:00",
                          "weekdays": [0, 1, 2, 3, 4, 5, 6], "holidays": []}],
        },
    )
    cfg["maker"]["ledger"] = ":memory:"
    arcus, rh = _sims(cfg, now)
    led = Ledger(":memory:")
    core = spy_runner.build_spy_core(cfg, arcus, rh, led, corporate=CorporateWatch.static(),
                                     clock=lambda: now)
    asyncio.run(core.start())
    # Step 1 places resting maker quotes; fill our bid, then step 2 books & logs active batch
    asyncio.run(core.step())
    arcus.on_trade(MARKET, ts=now, px=700.0, notional=350.0, aggressor="sell")
    with caplog.at_level("INFO", logger="spy.runner"):
        asyncio.run(spy_runner.run_spy_loop(
            core, stop=asyncio.Event(), wake=asyncio.Event(),
            notifier=spy_runner.SdNotifier(""), cfg=cfg,
            clock=lambda: now, tick_sec=0.01, monitor_interval_sec=0.0, max_steps=1,
        ))
    assert any("[monitor]" in r.message and ":buy:" in r.message for r in caplog.records)

    # Consecutive step errors: 3rd triggers cancel_all(reason="step_errors") without crashing
    alerts: List[str] = []
    cancels: List[str] = []

    async def boom():
        raise RuntimeError("transient 503")

    async def on_err(count: int, exc: Exception) -> None:
        if count == 1:
            alerts.append(f"err:{count}:{exc}")
        if count == spy_runner.STEP_ERRORS_BEFORE_CANCEL:
            cancels.append("cancelled")

    core.step = boom  # type: ignore[method-assign]
    steps = asyncio.run(spy_runner.run_spy_loop(
        core, stop=asyncio.Event(), wake=asyncio.Event(),
        notifier=spy_runner.SdNotifier(""), cfg=cfg,
        clock=lambda: now, tick_sec=0.01, monitor_interval_sec=60.0, max_steps=3,
        on_step_error=on_err,
    ))
    assert steps == 3 and len(alerts) == 1 and cancels == ["cancelled"]


def test_run_spy_process_daemon_mode_tolerates_stale_sampler_and_small_drawdown(tmp_path):
    now = 1_795_000_000.0
    cfg, cfg_hash = _live_like_cfg(tmp_path, rate_limit={"arcus_per_sec": 1000.0, "rh_per_sec": 1000.0})
    arcus, rh = _sims(cfg, now)
    # strict_ops=False warns instead of failing on stale sampler & $900 equity (>= $1000 - $150 campaign limit)
    code = asyncio.run(spy_runner.run_spy_process(
        cfg, cfg_hash, arcus, rh,
        corporate=CorporateWatch.static(),
        clock=lambda: now, tick_sec=0.01, max_steps=1,
        ledger=Ledger(":memory:"),
        probes=_good_probes(coverage_ok=False, arcus_eq=(900.0, 850.0), telegram_ok=False),
    ))
    assert code == 0

    # Below $850 (side_usd - campaign_loss_limit_usd) STILL fails even in daemon startup
    code_fail = asyncio.run(spy_runner.run_spy_process(
        cfg, cfg_hash, arcus, rh,
        corporate=CorporateWatch.static(),
        clock=lambda: now, tick_sec=0.01, max_steps=1,
        ledger=Ledger(":memory:"),
        probes=_good_probes(arcus_eq=(800.0, 800.0)),
    ))
    assert code_fail == 3


def test_run_spy_process_unbypassed_rate_limiter_single_point(tmp_path):
    now = 1_795_000_000.0
    cfg, cfg_hash = _live_like_cfg(tmp_path)  # keeps live rate_limit: 10/s Arcus, 1/s RH, pause 5s
    arcus, rh = _sims(cfg, now)
    built = []
    orig_build = spy_runner.build_spy_core

    def spy_build(*a, **kw):
        c = orig_build(*a, **kw)
        built.append(c)
        return c

    orig = spy_runner.build_spy_core
    spy_runner.build_spy_core = spy_build
    try:
        code = asyncio.run(spy_runner.run_spy_process(
            cfg, cfg_hash, arcus, rh,
            corporate=CorporateWatch.static(),
            clock=lambda: now, tick_sec=0.01, max_steps=1,
            ledger=Ledger(":memory:"),
            probes=_good_probes(),
        ))
    finally:
        spy_runner.build_spy_core = orig
    assert code == 0 and len(built) == 1
    assert (built[0].venue.per_sec, built[0].venue.pause_sec) == (10.0, 5.0)
    assert (built[0].hedge_venue.per_sec, built[0].hedge_venue.pause_sec) == (1.0, 5.0)


def test_preflight_allows_post_split_rh_market_id_after_review_and_rejects_spot(tmp_path):
    now = 1_795_000_000.0
    cfg, cfg_hash = _live_like_cfg(tmp_path)
    arcus, rh = _sims(cfg, now)

    async def relisted_rh():
        return {"symbol": "SPY", "market_id": 99, "market_type": "perp", "status": "active",
                "is_frozen": False, "multiplier": "1.0", "market_config": {"force_reduce_only": False}}

    async def spot_rh():
        return {"symbol": "SPY", "market_id": 2057, "market_type": "spot", "status": "active",
                "is_frozen": False, "multiplier": "1.0", "market_config": {"force_reduce_only": False}}

    # Before human review, non-26 market_id is rejected
    p_unreviewed = _good_probes()
    p_unreviewed.rh_details = relisted_rh
    rep_bad = asyncio.run(spy_runner.preflight_spy(
        cfg, cfg_hash, arcus, rh, corporate=CorporateWatch.static(),
        strict_ops=True, clock=lambda: now, probes=p_unreviewed,
    ))
    assert {c.name: c.status for c in rep_bad.checks}["admission"] == "FAIL"

    # Once reviewed_action_ids is populated, post-split new market_id passes
    cfg_rev, cfg_rev_hash = _live_like_cfg(tmp_path, corporate={"reviewed_action_ids": ["ca-split-1"]})
    rep_ok = asyncio.run(spy_runner.preflight_spy(
        cfg_rev, cfg_rev_hash, arcus, rh, corporate=CorporateWatch.static(),
        strict_ops=True, clock=lambda: now, probes=p_unreviewed,
    ))
    assert {c.name: c.status for c in rep_ok.checks}["admission"] == "PASS"

    # Non-perp market_type is always rejected even after review
    p_spot = _good_probes()
    p_spot.rh_details = spot_rh
    rep_spot = asyncio.run(spy_runner.preflight_spy(
        cfg_rev, cfg_rev_hash, arcus, rh, corporate=CorporateWatch.static(),
        strict_ops=True, clock=lambda: now, probes=p_spot,
    ))
    assert {c.name: c.status for c in rep_spot.checks}["admission"] == "FAIL"


def test_run_spy_process_preserves_latch_on_preflight_fail_and_keeps_deadman_armed(tmp_path):
    now = 1_795_000_000.0
    cfg, cfg_hash = _live_like_cfg(tmp_path, rate_limit={"arcus_per_sec": 1000.0, "rh_per_sec": 1000.0})
    arcus, rh = _sims(cfg, now)
    led = Ledger(":memory:")
    led.append("risk_level", ts=now - 10, market=MARKET, trigger="margin", level="L2", active=True)

    # 1. Failed preflight with ack_risk=True MUST NOT persist risk_ack!
    code = asyncio.run(spy_runner.run_spy_process(
        cfg, cfg_hash, arcus, rh, corporate=CorporateWatch.static(),
        ack_risk=True, clock=lambda: now, tick_sec=0.01, max_steps=1,
        ledger=led, probes=_good_probes(imf=0.50),
    ))
    assert code == 3 and latched_risk(led) and not led.events("risk_ack")

    # 2. Successful daemon startup calls refresh_dead_man(disarm=False) ONLY (never disarms before quoting)
    dm_calls: List[bool] = []

    async def fake_dm(*, disarm: bool = False) -> None:
        dm_calls.append(disarm)

    arcus.refresh_dead_man = fake_dm  # type: ignore[attr-defined]
    p = _good_probes()
    p.dead_man = None  # exercise real refresh_dead_man branch inside preflight_spy
    code2 = asyncio.run(spy_runner.run_spy_process(
        cfg, cfg_hash, arcus, rh, corporate=CorporateWatch.static(),
        ack_risk=True, clock=lambda: now, tick_sec=0.01, max_steps=1,
        ledger=led, probes=p,
    ))
    assert code2 == 0 and dm_calls == [False] and not latched_risk(led)


def test_run_spy_loop_logs_rh_quota_sampler_warning_and_missed_midnight_summary(tmp_path, caplog):
    now = dt.datetime(2026, 11, 27, 8, 0, tzinfo=TAIPEI).timestamp()
    cfg, _ = _live_like_cfg(tmp_path, rate_limit={"arcus_per_sec": 1000.0, "rh_per_sec": 1000.0})
    arcus, rh = _sims(cfg, now)
    led = Ledger(":memory:")
    yday_ts = dt.datetime(2026, 11, 26, 15, 0, tzinfo=TAIPEI).timestamp()
    led.append("risk_level", ts=yday_ts, market=MARKET, trigger="basis", level="REDUCE_ONLY",
               active=True, value=14.0, threshold=10.0)
    core = spy_runner.build_spy_core(cfg, arcus, rh, led, corporate=CorporateWatch.static(), clock=lambda: now)
    asyncio.run(core.start())

    async def rh_rl():
        return {"volume_quota_remaining": "950"}

    with caplog.at_level("INFO", logger="spy.runner"):
        asyncio.run(spy_runner.run_spy_loop(
            core, stop=asyncio.Event(), wake=asyncio.Event(),
            notifier=spy_runner.SdNotifier(""), cfg=cfg, rh_rl=rh_rl,
            clock=lambda: now, tick_sec=0.01, monitor_interval_sec=0.0, max_steps=1,
        ))
    assert any("[daily-summary] 2026-11-26" in r.message and "basis" in r.message for r in caplog.records)
    assert any("[monitor]" in r.message and "rh_quota=950" in r.message for r in caplog.records)
    assert any(r.levelname == "WARNING" and "depth sampler stale/missing" in r.message for r in caplog.records)
    assert len(led.events("daily_summary")) == 1


def test_spy_runner_unprobed_defaults_wiring(tmp_path, monkeypatch):
    """Single-point check exercising non-probed default branches of build_spy_core and preflight_spy."""
    import csv as _csv
    import time as _time
    import types
    sys.path.insert(0, str(ROOT / "tools"))
    from spy_depth_sampler import COLS  # noqa: E402

    now = _time.time()
    now_iso = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(int(now // 60 * 60)))
    depth_csv = tmp_path / "spy-depth.csv"
    with depth_csv.open("w", newline="") as f:
        w = _csv.writer(f)
        w.writerow(COLS)
        for vname in ("arcus", "rh"):
            w.writerow([now_iso, vname, "700", "1.0"] + ["0"] * (len(COLS) - 4))

    cfg, cfg_hash = _live_like_cfg(tmp_path)
    cfg["replay"]["depth_csv"] = str(depth_csv)

    seed = "22" * 32
    addr = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"
    creds = ArcusCredentials(addr.lower(), 0, seed, derive_ed25519_public_hex(seed))
    arcus_calls: List[str] = []

    async def fake_transport(method, path, headers, body):
        arcus_calls.append(f"{method} {path.split('?')[0]}")
        if path.startswith("/v1/markets"):
            return 200, {"markets": [{
                "marketId": 23, "marketDisplayName": "SPY-USD", "status": "ONLINE",
                "tickSize": "0.01", "stepSize": "0.0000001", "minOrderNotional": "5", "minOrderSize": "0.001",
            }]}
        if path.startswith("/v1/corporateActions"):
            return 200, {"corporateActions": []}
        if path.startswith("/v1/rateLimit"):
            return 200, {"order": {"used": 0, "cap": 20000}, "cancel": {"used": 0, "cap": 40000}}
        if path.startswith("/v1/account"):
            return 200, {"equity": "1000.0", "freeCollateral": "900.0", "marginState": "healthy"}
        if path.startswith("/v1/scheduleCancel"):
            return 200, {"ok": True}
        raise AssertionError(f"unexpected arcus call {method} {path}")

    arcus = ArcusVenue(ArcusRest(creds, transport=fake_transport, clock_ns=lambda: int(now * 1e9)),
                       MARKET, clock=lambda: now)
    asyncio.run(arcus.load())
    arcus.set_top_ts = now  # type: ignore[attr-defined]
    arcus._book.apply_ondo({"bids": [["700.0", "10"]], "asks": [["700.1", "10"]]})
    arcus._book.alive_ts = now

    rh = LighterHedgeVenue.from_rh_env(object(), HEDGE, env={
        "LIGHTER_ACCOUNT_INDEX": "47768", "LIGHTER_API_KEY_INDEX": "4", "LIGHTER_API_PRIVATE_KEY": "0xrh",
    })
    rh.base.market_id = 26

    class _FakeSigner:
        def create_auth_token_with_expiry(self):
            return "tok", None

    rh.base.signer = _FakeSigner()
    rh.base.book.apply_lighter(
        {"bids": [{"price": "700.0", "size": "10"}], "asks": [{"price": "700.1", "size": "10"}]},
        snapshot=True,
    )
    rh.base.book.alive_ts = now

    async def fake_rh_get(path, params=None, headers=None):
        if path == "/api/v1/orderBooks":
            return {"order_books": [{"symbol": "SPY", "status": "active"}]}
        if path == "/api/v1/orderBookDetails":
            return {"order_book_details": [{
                "symbol": "SPY", "market_id": 26, "market_type": "perp", "status": "active",
                "is_frozen": False, "multiplier": "1.0", "default_initial_margin_fraction": 5000,
                "market_config": {"force_reduce_only": False},
            }]}
        if path == "/api/v1/account":
            return {"code": 200, "accounts": [{
                "total_asset_value": "1000.0", "available_balance": "900.0",
                "positions": [{"market_id": 26, "initial_margin_fraction": "20.00", "margin_set_flag": 1, "position": "0"}],
            }]}
        if path == "/api/v1/accountLimits":
            return {"code": 200, "user_tier": "standard", "volume_quota_remaining": "1000"}
        raise AssertionError(f"unexpected rh path {path}")

    rh.base._get = fake_rh_get  # type: ignore[method-assign]

    # Verify build_spy_core wires CorporateWatch automatically when corporate=None
    core = spy_runner.build_spy_core(cfg, arcus, rh, Ledger(":memory:"), corporate=None, clock=lambda: now)
    assert core.corporate is not None

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr(spy_runner.subprocess, "run", lambda *a, **kw: types.SimpleNamespace(returncode=0, stdout="yes\n"))

    async def fake_skew(_sess, _url):
        return 0.05

    monkeypatch.setattr(spy_runner, "_http_date_skew", fake_skew)
    rep = asyncio.run(spy_runner.preflight_spy(
        cfg, cfg_hash, arcus, rh, corporate=core.corporate,
        strict_ops=True, book_timeout=0.0, clock=lambda: now, probes=None,
    ))
    assert rep.ok
    assert any("POST /v1/scheduleCancel" in c for c in arcus_calls)
    assert any("GET /v1/rateLimit" in c for c in arcus_calls)
    assert any("GET /v1/corporateActions/SPY-USD" in c for c in arcus_calls)


def test_discover_telegram_chats_parses_chats_handles_empty_and_redacts_token(monkeypatch):
    from entropy_arb.maker import alert as alert_mod

    seen_calls: List[tuple[str, Any]] = []

    class _FakeResp:
        def __init__(self, status: int, payload: Dict[str, Any]):
            self.status = status
            self._payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self, content_type=None):
            del content_type
            return self._payload

    class _FakeSession:
        def __init__(self, updates: List[Dict[str, Any]], raise_on_get: bool = False):
            self._updates = updates
            self._raise = raise_on_get

        def get(self, url, params=None, timeout=None):
            seen_calls.append((url, params))
            if self._raise:
                raise RuntimeError(f"GET {url} HTTP 401")
            if url.endswith("/getMe"):
                return _FakeResp(200, {"ok": True, "result": {"id": 9010, "username": "spy_test_bot"}})
            if url.endswith("/getUpdates"):
                assert params is None or "timeout" not in params
                return _FakeResp(200, {"ok": True, "result": self._updates})
            raise AssertionError(f"unexpected url {url}")

    updates = [
        {"update_id": 1, "message": {"chat": {"id": 111222, "type": "private", "username": "alice"}}},
        {"update_id": 2, "message": {"chat": {"id": 111222, "type": "private", "username": "alice"}}},
        {"update_id": 3, "edited_message": {"chat": {"id": -100999, "type": "supergroup", "title": "Desk"}}},
        {"update_id": 4, "channel_post": {"chat": {"id": -100888, "type": "channel", "title": "Alerts"}}},
        {"update_id": 5, "my_chat_member": {"chat": {"id": 333444, "type": "private", "first_name": "Bob"}}},
    ]
    info = asyncio.run(alert_mod.discover_telegram_chats(_FakeSession(updates), token="123:ABC"))
    assert [u for u, _ in seen_calls] == [
        "https://api.telegram.org/bot123:ABC/getMe",
        "https://api.telegram.org/bot123:ABC/getUpdates",
    ]
    assert info["bot_username"] == "spy_test_bot"
    assert info["update_count"] == 5
    assert info["chats"] == [
        {"chat_id": "111222", "type": "private", "label": "alice"},
        {"chat_id": "-100999", "type": "supergroup", "label": "Desk"},
        {"chat_id": "-100888", "type": "channel", "label": "Alerts"},
        {"chat_id": "333444", "type": "private", "label": "Bob"},
    ]
    rendered = alert_mod.render_telegram_discovery(info)
    assert "@spy_test_bot" in rendered and "TELEGRAM_CHAT_ID=111222" in rendered

    empty_info = asyncio.run(alert_mod.discover_telegram_chats(_FakeSession([]), token="123:ABC"))
    empty_txt = alert_mod.render_telegram_discovery(empty_info)
    assert empty_info["chats"] == [] and "@spy_test_bot" in empty_txt and "--find-telegram-chat" in empty_txt

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "SECRET_TOK_123")
    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(alert_mod.discover_telegram_chats(_FakeSession([], raise_on_get=True)))
    assert "SECRET_TOK_123" not in str(exc_info.value)


def test_spy_runner_cli_find_telegram_chat_exit_codes(tmp_path, capsys, monkeypatch):
    state: Dict[str, Any] = {
        "result": {"bot_id": 1, "bot_username": "spy_bot", "configured_chat_id": None, "update_count": 0, "chats": []}
    }

    async def fake_discover(_session):
        if "err" in state:
            raise RuntimeError(state["err"])
        return state["result"]

    monkeypatch.setattr(spy_runner, "discover_telegram_chats", fake_discover)

    assert spy_runner.main(["--find-telegram-chat"]) == 1
    assert "--find-telegram-chat" in capsys.readouterr().out

    out_json = tmp_path / "tg.json"
    state["result"] = {
        "bot_id": 1,
        "bot_username": "spy_bot",
        "configured_chat_id": "777",
        "update_count": 1,
        "chats": [{"chat_id": "777", "type": "private", "label": "jerel"}],
    }
    assert spy_runner.main(["--find-telegram-chat", "--json", str(out_json)]) == 0
    import json as _json
    ok_payload = _json.loads(out_json.read_text())
    assert ok_payload["ok"] is True and ok_payload["chats"][0]["chat_id"] == "777"

    err_json = tmp_path / "tg-err.json"
    state["err"] = "token unset"
    assert spy_runner.main(["--find-telegram-chat", "--json", str(err_json)]) == 1
    err_payload = _json.loads(err_json.read_text())
    assert err_payload["ok"] is False and "token unset" in err_payload["error"]


def test_collect_spy_status_and_cli_status_healthy_and_partial_failure(tmp_path, capsys, monkeypatch):
    import json as _json
    import yaml

    cfg, _ = _live_like_cfg(tmp_path)
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))

    led = Ledger(cfg["maker"]["ledger"])
    led.append("risk_level", ts=1_795_000_000.0, market=MARKET, trigger="margin", level="L2", active=True)
    led.close()

    seed = "33" * 32
    addr = "0x1111111111111111111111111111111111111111"
    creds = ArcusCredentials(addr, 0, seed, derive_ed25519_public_hex(seed))

    async def fake_arcus_transport(method, path, headers, body):
        del method, headers, body
        if path.startswith("/v1/markets"):
            return 200, {"markets": [{
                "marketId": 23, "marketDisplayName": "SPY-USD", "status": "ONLINE",
                "tickSize": "0.01", "stepSize": "0.0000001", "minOrderNotional": "5", "minOrderSize": "0.001",
            }]}
        if path.startswith("/v1/account/stats"):
            return 200, {"tradingFeeTier": {"level": 0, "feeDiscountPpm": 50000}}
        if path.startswith("/v1/account"):
            return 200, {"equity": "1012.5", "freeCollateral": "1000.0", "marginState": "healthy"}
        if path.startswith("/v1/positions"):
            return 200, {"positions": {}}
        if path.startswith("/v1/openOrders"):
            return 200, {"orders": [{"orderId": "o1"}]}
        if path.startswith("/v1/rateLimit"):
            return 200, {"order": {"used": 5, "cap": 20000}, "cancel": {"used": 10, "cap": 40000}}
        raise AssertionError(f"unexpected arcus path {path}")

    arcus = ArcusVenue(ArcusRest(creds, transport=fake_arcus_transport, clock_ns=lambda: 1_795_000_000_000_000_000), MARKET)

    rh = LighterHedgeVenue.from_rh_env(object(), HEDGE, env={
        "LIGHTER_ACCOUNT_INDEX": "47768", "LIGHTER_API_KEY_INDEX": "4", "LIGHTER_API_PRIVATE_KEY": "0xrh",
    })
    rh.base.market_id = 26

    class _FakeSigner:
        def create_auth_token_with_expiry(self):
            return "tok", None

    rh.base.signer = _FakeSigner()
    rh.base.init_signer = lambda: None  # type: ignore[method-assign]
    rh.base.close = lambda: asyncio.sleep(0)  # type: ignore[method-assign]

    async def fake_rh_get(path, params=None, headers=None):
        del params, headers
        if path == "/api/v1/orderBooks":
            return {"order_books": [{
                "symbol": "SPY", "market_id": 26, "status": "active",
                "supported_price_decimals": 2, "supported_size_decimals": 4,
                "min_base_amount": "0.01", "min_quote_amount": "10.0",
            }]}
        if path == "/api/v1/orderBookDetails":
            return {"order_book_details": [{
                "symbol": "SPY", "market_id": 26, "market_type": "perp", "status": "active",
                "is_frozen": False, "multiplier": "1.0", "default_initial_margin_fraction": 5000,
                "tick_size": 2, "size_decimals": 4, "price_decimals": 2,
                "min_base_amount": "0.01", "min_quote_amount": "10.0",
                "market_config": {"force_reduce_only": False},
            }]}
        if path == "/api/v1/account":
            return {"code": 200, "accounts": [{
                "total_asset_value": "998.0", "available_balance": "900.0",
                "positions": [{"market_id": 26, "initial_margin_fraction": "20.00", "margin_set_flag": 1, "position": "0"}],
            }]}
        if path == "/api/v1/accountLimits":
            return {"code": 200, "user_tier": "standard", "volume_quota_remaining": "950"}
        if path == "/api/v1/accountActiveOrders":
            return {"code": 200, "orders": [{"order_index": 1}]}
        raise AssertionError(f"unexpected rh path {path}")

    rh.base._get = fake_rh_get  # type: ignore[method-assign]
    monkeypatch.setattr(spy_runner.ArcusVenue, "from_env", classmethod(lambda cls, *a, **kw: arcus))
    monkeypatch.setattr(spy_runner.LighterHedgeVenue, "from_rh_env", classmethod(lambda cls, *a, **kw: rh))

    out_json = tmp_path / "status.json"
    code = spy_runner.main(["--config", str(cfg_path), "--status", "--json", str(out_json)])
    out_txt = capsys.readouterr().out
    assert code == 0 and "[status]" in out_txt
    snap = _json.loads(out_json.read_text())
    assert snap["ok"] is True
    assert snap["arcus"]["equity"] == 1012.5 and snap["arcus"]["open_order_count"] == 1
    assert snap["arcus"]["fee_discount_ppm"] == 50000
    assert snap["rh"]["equity"] == 998.0 and snap["rh"]["imf"] == 0.2 and snap["rh"]["open_order_count"] == 1
    assert snap["ledger"]["exists"] is True and snap["ledger"]["latched"][0]["trigger"] == "margin"

    # Partial failure: RH unavailable -> Arcus still rendered and exit code is 1.
    def broken_rh(*_a, **_kw):
        raise RuntimeError("missing LIGHTER_API_PRIVATE_KEY")

    monkeypatch.setattr(spy_runner.LighterHedgeVenue, "from_rh_env", classmethod(lambda cls, *a, **kw: broken_rh()))
    code2 = spy_runner.main(["--config", str(cfg_path), "--status"])
    out_txt2 = capsys.readouterr().out
    assert code2 == 1 and "arcus" in out_txt2 and "1012.50" in out_txt2 and "missing LIGHTER_API_PRIVATE_KEY" in out_txt2
