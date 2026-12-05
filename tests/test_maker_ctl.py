"""Tests for tools/maker_ctl.py (stop / resume subcommands and safety gates)."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from entropy_arb.maker.core import latched_risk as core_latched_risk  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
import tools.maker_ctl as ctl  # noqa: E402

CFG_SNIPPET = (
    "quote:\n"
    "  d_cap_bps: 6\n"
    "  ahead_depth_min_usd: 1000       # Ondo impactPriceQuoteSize\n"
    "  size_usd: 20\n"
)


def _make_valid_cfg(tmp_path: Path, ledger_path: Path, depth: int = 1000) -> Path:
    base = Path(ROOT, "maker.example.yaml").read_text()
    text = base.replace("logs/maker-replay.db", str(ledger_path)).replace(
        "ahead_depth_min_usd: 1000", f"ahead_depth_min_usd: {depth}"
    )
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(text)
    return cfg


def test_quiesce_and_restore_roundtrip_and_yaml_number_formats():
    for sample in (CFG_SNIPPET, "quote:\n  ahead_depth_min_usd: 1_000 # sep\n",
                   "quote:\n  ahead_depth_min_usd: 1e-2\n"):
        quiesced, old = ctl.quiesce_config_text(sample)
        assert old is not None
        assert str(ctl.NO_QUOTE_DEPTH) in quiesced
        assert ctl.quiesce_config_text(quiesced) == (quiesced, None)
        restored, prev = ctl.restore_config_text(quiesced, old)
        assert prev == ctl.NO_QUOTE_DEPTH
        assert ctl.depth_of(restored) == pytest.approx(old)

    assert "# Ondo impactPriceQuoteSize" in ctl.quiesce_config_text(CFG_SNIPPET)[0]
    with pytest.raises(ValueError):
        ctl.quiesce_config_text("quote:\n  size_usd: 20\n")
    with pytest.raises(ValueError):
        ctl.quiesce_config_text(CFG_SNIPPET + "  ahead_depth_min_usd: 5\n")
    with pytest.raises(ValueError):
        ctl.restore_config_text(CFG_SNIPPET, 0)
    with pytest.raises(ValueError):
        ctl.restore_config_text(CFG_SNIPPET, ctl.NO_QUOTE_DEPTH)


def test_classify_exposure_flat_dust_open_and_unknown_price_fails_safe():
    assert ctl.classify_exposure(0.394, -0.394, 100.0, 10.0) == ctl.Exposure.FLAT
    assert ctl.classify_exposure(0.394, -0.39, 100.0, 10.0) == ctl.Exposure.DUST
    assert ctl.classify_exposure(0.394, 0.0, 100.0, 10.0) == ctl.Exposure.OPEN
    assert ctl.classify_exposure(-0.2, 0.0, 100.0, 10.0) == ctl.Exposure.OPEN
    # Unknown price with non-zero net must never misclassify as dust.
    assert ctl.classify_exposure(0.5, 0.0, None, 10.0) == ctl.Exposure.OPEN
    assert ctl.classify_exposure(0.5, 0.0, 0.0, 10.0) == ctl.Exposure.OPEN


def test_readonly_ledger_missing_db_latched_risk_and_market_filtered_price(tmp_path):
    missing = ctl.ReadOnlyLedger(str(tmp_path / "does-not-exist.db"))
    assert missing.max_seq() == 0
    assert missing.events_after(0) == []
    assert missing.latched_risk() == []
    assert missing.last_fill_px(("SNDK-USD.P", "SNDK")) is None

    db_path = str(tmp_path / "l.db")
    led = Ledger(db_path)
    led.append("risk_level", ts=1.0, level="L2", trigger="api_errors", active=True)
    led.append("risk_level", ts=2.0, level="L1", trigger="stale_book", active=True)
    ro = ctl.ReadOnlyLedger(db_path)
    assert [e["trigger"] for e in ro.latched_risk()] == ["api_errors"]
    assert len(core_latched_risk(led)) == 1
    led.append("risk_ack", ts=3.0, cleared=["api_errors"])
    assert ro.latched_risk() == [] == core_latched_risk(led)
    led.append("risk_level", ts=4.0, level="HALT", trigger="x", active=True)
    assert len(ro.latched_risk()) == 1 == len(core_latched_risk(led))

    led.append("fill", ts=5.0, market="SNDK-USD.P", venue="ondo", fill_id="f1", px=102.5, qty=0.2)
    led.append("fill", ts=6.0, market="SPY-USD.P", venue="ondo", fill_id="f2", px=550.0, qty=0.1)
    assert ro.last_fill_px(("SNDK-USD.P", "SNDK")) == 102.5
    assert ro.last_fill_px(("OTHER",)) is None
    led.close()


def test_ledger_quote_filters_distinguish_accepted_passive_from_rejected_and_ioc(tmp_path):
    db_path = str(tmp_path / "q.db")
    led = Ledger(db_path)
    led.append("intent", ts=1.0, market="SNDK-USD.P", venue="ondo", coid="q-ok",
               action="place", side="buy", px=100.0, qty=0.2)
    led.append("place_result", ts=1.1, market="SNDK-USD.P", venue="ondo", coid="q-ok",
               result="accepted")
    led.append("intent", ts=2.0, market="SNDK-USD.P", venue="ondo", coid="q-rej",
               action="place", side="sell", px=101.0, qty=0.2)
    led.append("place_result", ts=2.1, market="SNDK-USD.P", venue="ondo", coid="q-rej",
               result="rejected")
    led.append("intent", ts=3.0, market="SNDK-USD.P", venue="ondo", coid="q-rl",
               action="place", side="buy", px=100.1, qty=0.2)
    led.append("place_result", ts=3.1, market="SNDK-USD.P", venue="ondo", coid="q-rl",
               result="rate_limited")
    led.append("intent", ts=4.0, market="SNDK-USD.P", venue="ondo", coid="u-1",
               action="place", ioc=True, side="sell", px=99.0, qty=0.2)
    led.append("place_result", ts=4.1, market="SNDK-USD.P", venue="ondo", coid="u-1",
               result="accepted")
    led.append("intent", ts=5.0, market="SNDK", venue="lighter", coid="h-1",
               action="place", ioc=True, side="sell", px=99.0, qty=0.2)
    led.append("place_result", ts=5.1, market="SNDK", venue="lighter", coid="h-1",
               result="accepted")
    led.close()

    ro = ctl.ReadOnlyLedger(db_path)
    assert ro.accepted_passive_quotes_after(0, "SNDK-USD.P") == [2]
    assert ro.passive_place_intents_after(0, "SNDK-USD.P") == [1, 3, 5]


def test_count_rate_limited_separates_ondo_and_total():
    log = (
        "2026-12-05 WARNING maker.runner rate limiter: rate_limited {'venue': 'ondo', 'call': 'fills'}\n"
        "2026-12-05 WARNING maker.runner rate limiter: rate_limited {\"venue\": \"ondo\"}\n"
        "2026-12-05 WARNING maker.runner rate limiter: rate_limited {'venue': 'lighter'}\n"
        "2026-12-05 INFO maker.runner normal step\n"
    )
    assert ctl.count_rate_limited(log, "ondo") == (2, 3)


def test_wait_startup_requires_new_run_and_fails_fast_on_auto_restart(tmp_path, monkeypatch):
    db_path = str(tmp_path / "w.db")
    led = Ledger(db_path)
    # Stale startup_ok without a preceding run must not satisfy wait_startup.
    led.append("startup_ok", ts=1.0, market="SNDK-USD.P", venue="ondo")
    led.append("run", ts=2.0, instance="sndk")
    led.append("startup_ok", ts=3.0, market="SNDK-USD.P", venue="ondo")
    led.close()

    monkeypatch.setattr(ctl, "service_state",
                        lambda _svc: {"ActiveState": "active", "SubState": "running", "NRestarts": "0"})
    assert ctl.wait_startup(ctl.ReadOnlyLedger(db_path), 0, "ondo-maker", 1.0, poll_sec=0.01) == 2

    db_fail = str(tmp_path / "wf.db")
    Ledger(db_fail).close()
    monkeypatch.setattr(ctl, "service_state",
                        lambda _svc: {"ActiveState": "activating", "SubState": "auto-restart", "NRestarts": "0"})
    t0 = time.monotonic()
    with pytest.raises(SystemExit):
        ctl.wait_startup(ctl.ReadOnlyLedger(db_fail), 0, "ondo-maker", 30.0, poll_sec=0.01)
    assert time.monotonic() - t0 < 1.0


def test_stop_keeps_active_latched_process_alive_without_restart(tmp_path, monkeypatch):
    db_path = tmp_path / "s1.db"
    led = Ledger(str(db_path))
    led.append("risk_level", ts=1.0, level="L2", trigger="api_errors", active=True)
    led.close()
    cfg = _make_valid_cfg(tmp_path, db_path, depth=1000)

    calls = []

    def fake_sh(*cmd):
        calls.append(cmd)
        if cmd[:3] == ("systemctl", "--user", "is-active"):
            return subprocess.CompletedProcess(cmd, 0, "inactive\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    seq_pos = iter([
        (0.5, 0.0, 100.0),    # initial: open
        (0.5, -0.5, 100.0),   # poll 1: flat
        (0.5, -0.5, 100.0),   # poll 2: flat
        (0.5, -0.5, 100.0),   # final after stop
    ])
    monkeypatch.setattr(ctl, "sh", fake_sh)
    monkeypatch.setattr(ctl, "service_state",
                        lambda _svc: {"ActiveState": "active", "SubState": "running", "NRestarts": "0"})
    monkeypatch.setattr(ctl, "poll_positions", lambda _t, cancel=False: next(seq_pos))
    monkeypatch.setattr(ctl.time, "sleep", lambda _s: None)

    args = ctl.build_parser().parse_args(["stop", "--config", str(cfg), "--timeout", "60"])
    rc = ctl.cmd_stop(args)
    assert rc == 0
    assert ctl.depth_of(cfg.read_text()) == ctl.NO_QUOTE_DEPTH
    assert not any("restart" in c for c in calls)
    assert any("stop" in c for c in calls)


def test_stop_fails_nonzero_when_unexpected_quotes_occur_after_restart(tmp_path, monkeypatch):
    db_path = tmp_path / "s2.db"
    Ledger(str(db_path)).close()
    cfg = _make_valid_cfg(tmp_path, db_path, depth=1000)
    calls = []

    def fake_sh(*cmd):
        calls.append(cmd)
        if cmd[:3] == ("systemctl", "--user", "restart"):
            led = Ledger(str(db_path))
            led.append("run", ts=1.0, instance="sndk1")
            led.append("startup_ok", ts=1.1, market="SNDK-USD.P", venue="ondo")
            led.append("intent", ts=1.2, market="SNDK-USD.P", venue="ondo",
                       coid="rogue-1", action="place", side="buy", px=100.0, qty=0.2)
            led.close()
        elif cmd[:3] == ("systemctl", "--user", "is-active"):
            return subprocess.CompletedProcess(cmd, 0, "inactive\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    cancel_calls = []

    def fake_pos(_t, cancel=False):
        cancel_calls.append(cancel)
        return (0.0, 0.0, 100.0)

    monkeypatch.setattr(ctl, "sh", fake_sh)
    monkeypatch.setattr(ctl, "service_state",
                        lambda _svc: {"ActiveState": "active", "SubState": "running", "NRestarts": "0"})
    monkeypatch.setattr(ctl, "poll_positions", fake_pos)
    monkeypatch.setattr(ctl.time, "sleep", lambda _s: None)

    args = ctl.build_parser().parse_args(["stop", "--config", str(cfg)])
    rc = ctl.cmd_stop(args)
    assert rc == 1
    assert any("stop" in c for c in calls)
    assert cancel_calls[-1] is True


def test_resume_keeps_config_quiesced_on_latched_refusal(tmp_path, monkeypatch):
    db_path = tmp_path / "r1.db"
    led = Ledger(str(db_path))
    led.append("risk_level", ts=1.0, level="L2", trigger="api_errors", active=True)
    led.close()
    cfg = _make_valid_cfg(tmp_path, db_path, depth=ctl.NO_QUOTE_DEPTH)

    monkeypatch.setattr(ctl, "service_state",
                        lambda _svc: {"ActiveState": "inactive", "SubState": "dead", "NRestarts": "0"})
    monkeypatch.setattr(ctl, "poll_positions", lambda _t, cancel=False: (0.0, 0.0, 100.0))

    args = ctl.build_parser().parse_args(["resume", "--config", str(cfg), "--depth", "1000"])
    with pytest.raises(SystemExit, match="latched risk"):
        ctl.cmd_resume(args)
    assert ctl.depth_of(cfg.read_text()) == ctl.NO_QUOTE_DEPTH


def test_resume_enables_timer_only_after_start_and_wait_startup(tmp_path, monkeypatch):
    db_path = tmp_path / "r2.db"
    Ledger(str(db_path)).close()
    cfg = _make_valid_cfg(tmp_path, db_path, depth=ctl.NO_QUOTE_DEPTH)
    order = []

    def fake_sh(*cmd):
        if cmd[:3] == ("systemctl", "--user", "start"):
            order.append("start")
        elif cmd[:3] == ("systemctl", "--user", "enable"):
            order.append("enable_timer")
        elif cmd[0] == "journalctl":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_wait(_led, _since, _svc, _timeout, *, poll_sec=2.0):
        order.append("wait_startup")
        return 1

    def fake_state(_svc):
        if "start" in order:
            return {"ActiveState": "active", "SubState": "running", "NRestarts": "0"}
        return {"ActiveState": "inactive", "SubState": "dead", "NRestarts": "0"}

    monkeypatch.setattr(ctl, "sh", fake_sh)
    monkeypatch.setattr(ctl, "wait_startup", fake_wait)
    monkeypatch.setattr(ctl, "service_state", fake_state)
    monkeypatch.setattr(ctl, "poll_positions", lambda _t, cancel=False: (0.0, 0.0, 100.0))
    monkeypatch.setattr(ctl.ReadOnlyLedger, "accepted_passive_quotes_after",
                        lambda self, seq, market, hedge_venue="lighter": [10])

    args = ctl.build_parser().parse_args(
        ["resume", "--config", str(cfg), "--depth", "1000", "--enable-timer"]
    )
    rc = ctl.cmd_resume(args)
    assert rc == 0
    assert order == ["start", "wait_startup", "enable_timer"]
    assert ctl.depth_of(cfg.read_text()) == 1000.0


def test_cli_subcommands_parse_stop_and_resume():
    p = ctl.build_parser()
    s = p.parse_args(["stop", "--disable-timer", "--timeout", "60"])
    assert s.cmd == "stop" and s.disable_timer is True and s.timeout == 60.0

    r = p.parse_args(["resume", "--depth", "1000", "--ack-risk", "--enable-timer"])
    assert r.cmd == "resume" and r.depth == 1000.0 and r.ack_risk is True and r.enable_timer is True

    with pytest.raises(SystemExit):
        p.parse_args([])
