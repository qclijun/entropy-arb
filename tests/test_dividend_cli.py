"""Dividend scanner ticket 06: xdividend thin CLI (offline, fake provider).

--once must reproduce library `evaluate` on the same inputs; the T05 EWY
timing (final at 00:00:44 -> 1756s window; arrival 00:31 -> no prompts)
runs through the CLI; CEX-only discovery lists missing HL legs; missing
predicted funding stays UNKNOWN and blocks upgrade; state round-trips and
corrupt state restarts without crashing; symbols.txt round-trips
tools/xcollect.load_symbols; the import surface stays read-only.
"""
import ast
import dataclasses
import datetime as dt
import importlib.util
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import pytest  # noqa: E402

from entropy_arb.cross.dividend import DividendView, PairScenario, evaluate  # noqa: E402
from entropy_arb.cross.dividend_books import LegQuote  # noqa: E402
from entropy_arb.cross.dividend_events import (  # noqa: E402
    AdmissionEvidence,
    ComponentAmount,
    DividendConfig,
    EventRevision,
    LegRule,
)
from entropy_arb.cross.dividend_funding import (  # noqa: E402
    ExitEvidence,
    FundingPoint,
    StressAssumptions,
)
from entropy_arb.cross.dividend_recording import (  # noqa: E402
    LegClock,
    RecordingRequest,
    UtcInterval,
    build_recording_plan,
    first_path_required_market_ids,
)
import xdividend  # noqa: E402

LONG, SHORT = "binance.EWY", "hl-io.EWY"
EVENT_ID = "EWY:CASH_DISTRIBUTION:2026Q4"
UTC = dt.timezone.utc


def ts(hms):
    return int(dt.datetime(2026, 12, 15, *hms, tzinfo=UTC).timestamp())


def admission(market):
    return AdmissionEvidence(
        market_id=market, security_id="EWY", issuer="iShares",
        share_class="common", leverage_direction="NONE", leverage_multiple=1.0,
        split_version="v3", native_symbol="EWY", economic_multiplier=1.0,
        qty_step=0.01, min_notional=5.0, verified_ts=50,
        evidence_expires_ts=4_000_000_000, source_ref="spec:EWY")


def final_revision(received_ts, seq=1):
    return EventRevision(
        revision_id="rev1", security_id="EWY", action_type="CASH_DISTRIBUTION",
        batch="2026Q4", scope="ISSUER", ex_date=dt.date(2026, 12, 24),
        received_ts=received_ts, received_seq=seq, source_ref="issuer:cal",
        components=(ComponentAmount(kind="ORDINARY", status="FINAL",
                                    amount_low=16.0, amount_high=16.0,
                                    currency="USD"),),
        verified_ts=received_ts)


def rule(market, seq, venue):
    return LegRule(event_id=EVENT_ID, venue=venue, native_id=market,
                   compensation="FULL" if market == LONG else "EXPLICIT_NONE",
                   received_ts=0, received_seq=seq, source_ref="rule:1",
                   eligibility_snapshot_ts=40, eligibility_verified=True,
                   exclusion_verified=True, basis="VERIFIED",
                   evidence_expires_ts=4_000_000_000, verified_ts=50)


def clock(market, venue, end):
    return LegClock(event_id=EVENT_ID, market_id=market, venue=venue,
                    eligible=(UtcInterval(0, end),),
                    eligibility_snapshot_ts=100, eligibility_verified=True,
                    evidence_expires_ts=4_000_000_000, source_ref="clock:1")


def quote(market, seq, t):
    if market == LONG:
        return LegQuote(market_id=market, received_seq=seq, received_ts_ms=t * 1000,
                        bids=((99.0, 100.0),), asks=((100.0, 100.0),), age_ms=10)
    return LegQuote(market_id=market, received_seq=seq, received_ts_ms=t * 1000,
                    bids=((98.0, 100.0),), asks=((101.0, 100.0),), age_ms=10)


def scenario(seq=4, **kw):
    base = dict(
        event_id=EVENT_ID, long_market_id=LONG, short_market_id=SHORT,
        received_seq=seq, long_open_fee=0.01, short_open_fee=0.01,
        long_exit_fee=0.01, short_exit_fee=0.01, other_incremental_costs=0.0,
        expected_exit_ts=None, delayed_exit_ts=None, source_ref="scen:1")
    base.update(kw)
    return PairScenario(**base)


def make_view(now, seq, *, deadline, arrival=None, quotes=None, scen=None,
              plan=None, admissions=None):
    arrival = arrival if arrival is not None else now - 100
    return DividendView(
        cursor_seq=10_000 + seq,
        revisions=(final_revision(arrival),),
        leg_rules=(rule(LONG, 2, "binance"), rule(SHORT, 3, "hl-io")),
        admissions=admissions if admissions is not None
        else (admission(LONG), admission(SHORT)),
        clocks=(clock(LONG, "binance", deadline), clock(SHORT, "hl-io", deadline)),
        quotes=quotes if quotes is not None else (quote(LONG, seq, now),
                                                  quote(SHORT, seq + 1, now)),
        scenarios=(scen if scen is not None else scenario(
            expected_exit_ts=deadline - 1000, delayed_exit_ts=deadline - 500,
            exit_evidence=ExitEvidence(expected_exit_ts=deadline - 1000,
                                       basis="SAME_SCALE_EXIT_BOOK", reliable=True,
                                       source_ref="book:exit"),
            stress=StressAssumptions(0.0, 0.0, 0.0)),),
        recording_plan=plan)


class SeqProvider:
    """Injected view provider: one prepared view per tick, in order."""

    def __init__(self, views):
        self.views = list(views)
        self.calls = []

    def __call__(self, now_ts, tick):
        self.calls.append((now_ts, tick))
        return self.views[tick]


class FakeClock:
    def __init__(self, start):
        self.now = start
        self.sleeps = []

    def time(self):
        return float(self.now)

    def sleep(self, sec):
        self.sleeps.append(sec)
        self.now += int(sec)


def read_jsonl(out):
    path = out / "dividend.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def cli_cfg():
    return DividendConfig(scan_tiers_usd=(500.0,), safety_margin_sec=0)


# --- --once e2e == library evaluate --------------------------------------------

def test_once_e2e_matches_library_evaluate(tmp_path, capsys):
    now = ts((0, 10, 0))
    deadline = ts((0, 30, 0))
    view = make_view(now, 10, deadline=deadline, arrival=ts((0, 0, 44)))
    cfg = cli_cfg()
    expected = evaluate(now, view, cfg)
    provider = SeqProvider([view])

    rc = xdividend.main(["--once", "--out", str(tmp_path),
                         "--tiers", "500", "--safety-margin", "0"],
                        provider=provider, now_fn=lambda: float(now),
                        sleep_fn=lambda s: None)
    assert rc == 0
    records = read_jsonl(tmp_path)
    assert len(records) == 1
    rec = records[0]
    assert rec["config_version"] == cfg.version == rec["config_digest"]
    exp = next(s for s in expected.scores
             if s.long_market_id == LONG and s.short_market_id == SHORT)
    got = next(s for s in rec["scores"]
               if s["long_market_id"] == LONG and s["short_market_id"] == SHORT)
    assert got["tier_usd"] == exp.tier_usd == 500.0
    assert got["eligible"] == exp.eligible_for_continuity
    assert got["base_yield"] == pytest.approx(exp.base_yield)
    assert got["seconds_left"] == exp.seconds_left
    out = capsys.readouterr().out
    assert "health=" in out and "EWY" in out  # format_human_summary on stdout
    assert "config_version=" in out  # startup config listing
    assert (tmp_path / "state.json").exists()


# --- short loop: cadence + alert printed once -----------------------------------

def test_short_loop_alert_transition_printed_once(tmp_path, capsys):
    t0 = ts((0, 10, 0))
    deadline = ts((0, 30, 0))
    views = [make_view(t0 + 10 * i, 10 + 2 * i, deadline=deadline,
                       arrival=ts((0, 0, 44))) for i in range(4)]
    clock = FakeClock(t0)
    rc = xdividend.main(["--duration", "35", "--out", str(tmp_path),
                         "--tiers", "500", "--cadence", "10"],
                        provider=SeqProvider(views), now_fn=clock.time,
                        sleep_fn=clock.sleep)
    assert rc == 0
    assert clock.sleeps == [10, 10, 10]  # cadence from DividendConfig/gap
    records = read_jsonl(tmp_path)
    assert len(records) == 4
    transitions = [t for r in records for t in r["transitions"]
                   if t["kind"] == "FINAL_OPPORTUNITY"]
    assert len(transitions) == 1  # third consecutive valid sample, once
    out = capsys.readouterr().out
    assert out.count("ALERT FINAL_OPPORTUNITY") == 1


# --- T05 EWY timing through the CLI ----------------------------------------------

def test_t05_final_at_000044_window_at_most_1756s(tmp_path, capsys):
    now = ts((0, 0, 44))
    deadline = ts((0, 30, 0))
    view = make_view(now, 10, deadline=deadline, arrival=now)
    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "500"],
                        provider=SeqProvider([view]),
                        now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    rec = read_jsonl(tmp_path)[0]
    score = next(s for s in rec["scores"]
                 if s["long_market_id"] == LONG and s["short_market_id"] == SHORT)
    assert score["seconds_left"] == 1756  # 00:00:44 -> 00:30:00, zero margin
    assert score["eligible"] is True


def test_t05_arrival_at_0031_gives_no_open_prompts(tmp_path, capsys):
    now = ts((0, 31, 0))
    deadline = ts((0, 30, 0))
    view = make_view(now, 10, deadline=deadline, arrival=now)
    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "500"],
                        provider=SeqProvider([view]),
                        now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    rec = read_jsonl(tmp_path)[0]
    score = next(s for s in rec["scores"]
                 if s["long_market_id"] == LONG and s["short_market_id"] == SHORT)
    assert score["eligible"] is False
    assert score["seconds_left"] == 0
    assert rec["transitions"] == []
    assert "FINAL_OPPORTUNITY" not in capsys.readouterr().out


# --- CEX-only: missing HL legs in health + plan gaps ------------------------------

def test_cex_only_health_lists_missing_hl_legs_and_plan_gaps(tmp_path, capsys):
    now = ts((0, 10, 0))
    deadline = ts((0, 30, 0))
    required = first_path_required_market_ids("EWY")
    plan = build_recording_plan(
        (RecordingRequest(EVENT_ID, LONG, "binance", end_ts=deadline + 3600,
                          discovered_ts=now - 100,
                          event_instant_ts=deadline),),
        discovered_market_ids=(LONG,), required_market_ids=required,
        now_ts=now)
    view = make_view(now, 10, deadline=deadline, arrival=now - 100,
                     quotes=(quote(LONG, 10, now),),
                     admissions=(admission(LONG), admission(SHORT),
                                 admission("hl-xyz.EWY")),
                     plan=plan)
    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "500"],
                        provider=SeqProvider([view]),
                        now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    rec = read_jsonl(tmp_path)[0]
    assert rec["health"]["status"] == "INCOMPLETE"
    assert set(rec["health"]["missing_market_ids"]) >= {"hl-io.EWY", "hl-xyz.EWY"}
    gap_markets = {g["market_id"] for g in rec["health"]["gaps"]}
    assert {"hl-io.EWY", "hl-xyz.EWY"} <= gap_markets
    assert "missing_quote:hl-io.EWY" in capsys.readouterr().out or \
        "hl-io.EWY" in (tmp_path / "dividend.jsonl").read_text()


# --- missing predicted funding -> UNKNOWN blocks upgrade ---------------------------

def test_missing_predicted_funding_unknown_blocks_upgrade(tmp_path, capsys):
    now = ts((0, 10, 0))
    deadline = ts((0, 30, 0))
    unknown_point = FundingPoint(venue="binance", market_id=LONG,
                                 settlement_ts=now + 100, side=+1,
                                 rate=None, mark_price=100.0,
                                 source_ref="binance:premiumIndex:EWYUSDT")
    scen = scenario(
        expected_exit_ts=deadline - 1000, delayed_exit_ts=deadline - 500,
        exit_evidence=ExitEvidence(expected_exit_ts=deadline - 1000,
                                   basis="SAME_SCALE_EXIT_BOOK", reliable=True,
                                   source_ref="book:exit"),
        stress=StressAssumptions(0.0, 0.0, 0.0),
        long_funding_points=(unknown_point,))
    view = make_view(now, 10, deadline=deadline, arrival=now - 100, scen=scen)
    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "500"],
                        provider=SeqProvider([view]),
                        now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    score = next(s for s in read_jsonl(tmp_path)[0]["scores"]
                 if s["long_market_id"] == LONG and s["short_market_id"] == SHORT)
    assert score["eligible"] is False
    assert score["regular_funding_net"] is None  # UNKNOWN, never silent 0
    assert any("funding_unknown" in r for r in score["reasons"])


# --- state round-trip + corrupt recovery --------------------------------------------

def test_state_round_trip_preserves_continuity(tmp_path, capsys):
    t0 = ts((0, 10, 0))
    deadline = ts((0, 30, 0))
    views = [make_view(t0 + 10 * i, 10 + 2 * i, deadline=deadline,
                       arrival=t0 - 100) for i in range(3)]
    clock = FakeClock(t0)
    # Two ticks via a short duration run, then a fresh --once process (new
    # tracker loaded from state.json) supplies the third valid sample.
    xdividend.main(["--duration", "15", "--out", str(tmp_path), "--tiers", "500"],
                   provider=SeqProvider(views[:2]), now_fn=clock.time,
                   sleep_fn=clock.sleep)
    capsys.readouterr()
    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "500"],
                        provider=SeqProvider([views[2]]),
                        now_fn=lambda: float(t0 + 20), sleep_fn=lambda s: None)
    assert rc == 0
    out = capsys.readouterr().out
    assert "ALERT FINAL_OPPORTUNITY" in out  # continuity survived the restart


def test_corrupt_state_recovers_from_scratch_without_crashing(tmp_path, capsys):
    (tmp_path / "state.json").write_text("{not json!!")
    now = ts((0, 10, 0))
    view = make_view(now, 10, deadline=ts((0, 30, 0)), arrival=now - 100)
    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "500"],
                        provider=SeqProvider([view]),
                        now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    out = capsys.readouterr().out
    assert "state_corrupt" in out  # restart confirmation visible, no crash
    assert len(read_jsonl(tmp_path)) == 1
    # Recovered state file is valid JSON again.
    json.loads((tmp_path / "state.json").read_text())


# --- symbols.txt round-trips xcollect.load_symbols ------------------------------------

def test_symbols_txt_round_trips_load_symbols(tmp_path, capsys):
    now = ts((0, 10, 0))
    deadline = ts((0, 30, 0))
    plan = build_recording_plan(
        (RecordingRequest(EVENT_ID, LONG, "binance", end_ts=deadline + 3600,
                          discovered_ts=now - 100, event_instant_ts=deadline),
         RecordingRequest(EVENT_ID, SHORT, "hl-io", end_ts=deadline + 3600,
                          discovered_ts=now - 100, event_instant_ts=deadline)),
        discovered_market_ids=(LONG, SHORT),
        required_market_ids=first_path_required_market_ids("EWY"),
        now_ts=now)
    view = make_view(now, 10, deadline=deadline, arrival=now - 100, plan=plan)
    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "500"],
                        provider=SeqProvider([view]),
                        now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    spec = importlib.util.spec_from_file_location(
        "xcollect_tool", os.path.join(os.path.dirname(__file__), "..",
                                      "tools", "xcollect.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.load_symbols(tmp_path / "symbols.txt") == {"EWY"}


# --- read-only import surface ----------------------------------------------------------

def test_cli_import_surface_has_no_order_path():
    path = os.path.join(os.path.dirname(__file__), "..", "tools", "xdividend.py")
    tree = ast.parse(open(path).read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{a.name}" for a in node.names)
    joined = " ".join(sorted(imported))
    assert "execute" not in joined
    assert "xlive" not in joined
    src = open(path).read()
    for forbidden in ("cross.execute", "place_order", "systemctl",
                      "subprocess", "os.system"):
        assert forbidden not in src, forbidden


def test_cli_config_digest_matches_dataclass_defaults(tmp_path, capsys):
    defaults = DividendConfig()
    assert xdividend.build_config(xdividend.parse_args(
        ["--out", str(tmp_path)])).digest() == defaults.digest()
    custom = xdividend.build_config(xdividend.parse_args(
        ["--out", str(tmp_path), "--cadence", "5", "--safety-margin", "60",
         "--min-base-yield", "0.03", "--tiers", "500,2000"]))
    assert custom.alert_cadence_sec == 5 and custom.safety_margin_sec == 60
    assert custom.min_base_yield == pytest.approx(0.03)
    assert custom.scan_tiers_usd == (500.0, 2000.0)
    assert custom.digest() != defaults.digest()


@pytest.mark.live
def test_live_once_smoke_discovers_required_path(tmp_path):
    rc = xdividend.main(["--once", "--out", str(tmp_path), "--venues",
                         "hl,binance", "--symbols", "EWY"])
    assert rc == 0
    rec = read_jsonl(tmp_path)[0]
    assert rec["config_version"]
    assert (tmp_path / "symbols.txt").exists()


# --- review fixes: default-path required markets + live builder seam ---------------

FIXDIR = os.path.join(os.path.dirname(__file__), "fixtures")


def load_fixture(name):
    with open(os.path.join(FIXDIR, name)) as f:
        return json.load(f)


def _fixture_fetchers(calls=None):
    def binance_fetch(symbol):
        if calls is not None:
            calls.append(("binance", symbol))
        return load_fixture(
            "binance-premium-index-ewyusdt-sample-2026-12-16.json")["payload"]

    def hl_pred_fetch(dex):
        if calls is not None:
            calls.append(("hl_pred", dex))
        return load_fixture(
            "hl-predicted-fundings-sample-2026-12-16.json")["rows"]

    def hl_ctx_fetch(dex):
        if calls is not None:
            calls.append(("hl_ctx", dex))
        return load_fixture(
            "hl-meta-ctx-io-ewy-sample-2026-12-16.json")["payload"]

    return binance_fetch, hl_pred_fetch, hl_ctx_fetch


def _ewy_markets():
    from entropy_arb.cross.symbols import Market
    return [Market(venue="binance", base="EWY", native="EWYUSDT"),
            Market(venue="hl-io", base="EWY", native="io:EWY")]


def test_default_path_without_symbols_reports_missing_hl_legs(tmp_path, capsys):
    # Fix 1: no --symbols on the command line; fake discovery has only the
    # Binance leg, so required markets derive from the discovered base and
    # the health/coverage gaps must name the missing HL legs.
    now = ts((0, 10, 0))
    deadline = ts((0, 30, 0))
    captured = {}

    def provider(now_ts, tick):
        calls = []
        binance_fetch, hl_pred_fetch, hl_ctx_fetch = _fixture_fetchers(calls)
        view, sources = xdividend.build_live_view(
            now_ts=now_ts, markets=_ewy_markets()[:1],  # binance leg only
            quotes=(quote(LONG, 10, now_ts),),
            revisions=(final_revision(now_ts - 100),),
            next_seq_box=[100],
            binance_premium_fetcher=binance_fetch,
            hl_predicted_fetcher=hl_pred_fetch,
            hl_ctx_fetcher=hl_ctx_fetch,
            admissions=(admission(LONG), admission(SHORT)))
        captured["view"] = view
        captured["sources"] = sources
        captured["calls"] = calls
        return view

    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "500"],
                        provider=provider, now_fn=lambda: float(now),
                        sleep_fn=lambda s: None)
    assert rc == 0  # note: no --symbols passed anywhere above
    rec = read_jsonl(tmp_path)[0]
    assert set(rec["health"]["missing_market_ids"]) >= {"hl-io.EWY", "hl-xyz.EWY"}
    gap_markets = {g["market_id"] for g in rec["health"]["gaps"]}
    assert {"hl-io.EWY", "hl-xyz.EWY"} <= gap_markets
    assert set(captured["sources"]["missing_market_ids"]) >= {
        "hl-io.EWY", "hl-xyz.EWY"}
    assert captured["view"].recording_plan.required_market_ids == (
        "binance.EWY", "hl-io.EWY", "hl-xyz.EWY")


def test_adapter_builder_view_evaluate_chain_missing_funding_blocks(tmp_path, capsys):
    # Fix 2: fixture payloads -> adapters -> build_live_view -> DividendView
    # -> evaluate (through the CLI --once seam). HL builder-dex predicted
    # funding is absent (UNKNOWN) and the HL ctx carries no settlement
    # instant, so the short leg's funding stays UNKNOWN and blocks upgrade.
    # No hand-made FundingPoint is injected anywhere.
    now = ts((0, 10, 0))
    deadline = ts((0, 30, 0))
    captured = {}

    def provider(now_ts, tick):
        calls = []
        binance_fetch, hl_pred_fetch, hl_ctx_fetch = _fixture_fetchers(calls)
        view, sources = xdividend.build_live_view(
            now_ts=now_ts, markets=_ewy_markets(),
            quotes=(quote(LONG, 10, now_ts), quote(SHORT, 11, now_ts)),
            revisions=(final_revision(now_ts - 100),),
            next_seq_box=[100],
            binance_premium_fetcher=binance_fetch,
            hl_predicted_fetcher=hl_pred_fetch,
            hl_ctx_fetcher=hl_ctx_fetch,
            admissions=(admission(LONG), admission(SHORT)),
            clocks=(clock(LONG, "binance", deadline),
                    clock(SHORT, "hl-io", deadline)))
        captured["view"] = view
        captured["sources"] = sources
        captured["calls"] = calls
        return view

    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "500"],
                        provider=provider, now_fn=lambda: float(now),
                        sleep_fn=lambda s: None)
    assert rc == 0
    # Symbol-from-scope regression: fetchers were asked for EWY markets in
    # scope (EWYUSDT / dex io), never a hard-coded BTC probe.
    assert ("binance", "EWYUSDT") in captured["calls"]
    assert ("hl_ctx", "io") in captured["calls"]
    assert not any(v == "BTC" for _k, v in captured["calls"])
    view = captured["view"]
    # Live leg rules are explicit UNKNOWN, never filled in.
    assert view.leg_rules and all(r.compensation == "UNKNOWN"
                                  for r in view.leg_rules)
    # Funding wiring: Binance point carries the fixture rate with the
    # verified ms->s settlement; the HL point has the ctx rate but an
    # UNKNOWN settlement instant (None, never epoch 0).
    scen = next(s for s in view.scenarios
                if s.long_market_id == LONG and s.short_market_id == SHORT)
    long_pt = scen.long_funding_points[0]
    short_pt = scen.short_funding_points[0]
    assert long_pt.rate == pytest.approx(0.00002246)
    assert long_pt.settlement_ts == 1797436800  # 1797436800000 ms -> s
    assert short_pt.rate == pytest.approx(0.0000095709)
    assert short_pt.settlement_ts is None
    assert "UNKNOWN" in short_pt.source_ref
    hl_src = captured["sources"]["funding:hl-io.EWY"]
    assert any("UNKNOWN" in r for r in hl_src["reasons"])
    rec = read_jsonl(tmp_path)[0]
    score = next(s for s in rec["scores"]
                 if s["long_market_id"] == LONG and s["short_market_id"] == SHORT)
    assert score["eligible"] is False  # UNKNOWN funding blocks upgrade
    assert score["regular_funding_net"] is None  # never a silent zero
    assert any("funding_unknown" in r for r in score["reasons"])


# --- review fixes: state config-version, CLI field mapping, runtime read-only ------

def test_config_change_state_restore_starts_fresh_with_warning(tmp_path, capsys):
    t0 = ts((0, 10, 0))
    deadline = ts((0, 30, 0))
    views = [make_view(t0 + 10 * i, 10 + 2 * i, deadline=deadline,
                       arrival=t0 - 100) for i in range(3)]
    clock = FakeClock(t0)
    xdividend.main(["--duration", "15", "--out", str(tmp_path), "--tiers", "500"],
                   provider=SeqProvider(views[:2]), now_fn=clock.time,
                   sleep_fn=clock.sleep)
    capsys.readouterr()
    # Same out dir, different config digest (--tiers 2000): continuity must
    # NOT carry silently across the change; the 3rd sample alone cannot alert.
    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "2000"],
                        provider=SeqProvider([views[2]]),
                        now_fn=lambda: float(t0 + 20), sleep_fn=lambda s: None)
    assert rc == 0
    out = capsys.readouterr().out
    assert "state_config_mismatch" in out
    assert "ALERT FINAL_OPPORTUNITY" not in out


def test_state_json_round_trip_preserves_every_field_group(tmp_path, capsys):
    t0 = ts((0, 10, 0))
    deadline = ts((0, 30, 0))
    views = [make_view(t0 + 10 * i, 10 + 2 * i, deadline=deadline,
                       arrival=t0 - 100) for i in range(3)]
    fclock = FakeClock(t0)
    xdividend.main(["--duration", "25", "--out", str(tmp_path), "--tiers", "500"],
                   provider=SeqProvider(views), now_fn=fclock.time,
                   sleep_fn=fclock.sleep)
    capsys.readouterr()
    cfg = xdividend.build_config(xdividend.parse_args(
        ["--out", str(tmp_path), "--tiers", "500"]))
    tracker = xdividend.load_tracker(tmp_path, cfg, print)
    snap = tracker.snapshot()
    assert len(snap.seen_evals) == 3
    entries = dict(snap.entries)
    st = entries[(EVENT_ID, "rev1", LONG, SHORT, 500.0)]
    assert st.count == 3
    assert st.last_valid_ts == t0 + 20
    assert st.last_seqs == (14, 15)
    assert st.fingerprint is not None
    assert st.alerted_final is True
    assert st.alerted_estimate is False


def test_each_cli_flag_maps_onto_its_config_field(tmp_path):
    defaults = DividendConfig()
    cases = [
        (["--cadence", "5"], "alert_cadence_sec", 5),
        (["--confirm-samples", "7"], "alert_confirm_samples", 7),
        (["--safety-margin", "60"], "safety_margin_sec", 60),
        (["--min-base-yield", "0.03"], "min_base_yield", pytest.approx(0.03)),
        (["--tiers", "500,2000"], "scan_tiers_usd", (500.0, 2000.0)),
        (["--source-poll-sec", "120"], "source_poll_sec", 120),
        (["--source-backoff-base-sec", "30"], "source_backoff_base_sec", 30),
        (["--source-backoff-max-sec", "600"], "source_backoff_max_sec", 600),
        (["--source-max-age-sec", "86400"], "source_max_age_sec", 86400),
    ]
    for args, field, expected in cases:
        cfg = xdividend.build_config(xdividend.parse_args(
            ["--out", str(tmp_path)] + args))
        assert getattr(cfg, field) == expected, field
        assert cfg.digest() != defaults.digest(), field


def test_recording_config_flags_change_plan_and_digest(tmp_path):
    from entropy_arb.cross.dividend_recording import RecordingConfig
    assert xdividend.build_recording_config(
        xdividend.parse_args(["--out", str(tmp_path)])) == RecordingConfig()
    custom = xdividend.build_recording_config(xdividend.parse_args(
        ["--out", str(tmp_path), "--pre-record-sec", "3600",
         "--unlock-timeout-sec", "120"]))
    assert custom.pre_record_sec == 3600 and custom.unlock_timeout_sec == 120
    assert custom.digest() != RecordingConfig().digest()
    # And the CLI plan building actually consumes it: plan version/config differ.
    now = ts((0, 10, 0))
    binance_fetch, hl_pred_fetch, hl_ctx_fetch = _fixture_fetchers()
    plan_versions = []
    for rcfg in (RecordingConfig(), custom):
        view, _src = xdividend.build_live_view(
            now_ts=now, markets=_ewy_markets(), quotes=(),
            revisions=(), next_seq_box=[0],
            binance_premium_fetcher=binance_fetch,
            hl_predicted_fetcher=hl_pred_fetch, hl_ctx_fetcher=hl_ctx_fetch,
            recording_cfg=rcfg)
        plan_versions.append((view.recording_plan.version,
                              view.recording_plan.config_version))
    assert plan_versions[0] != plan_versions[1]
    assert plan_versions[1][1] == custom.version


def _ast_imported_names(path):
    tree = ast.parse(open(path).read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{a.name}" for a in node.names)
    return imported


def test_cli_and_sources_import_surfaces_have_no_order_path():
    base = os.path.join(os.path.dirname(__file__), "..")
    for rel in ("tools/xdividend.py", "entropy_arb/cross/dividend_sources.py"):
        path = os.path.join(base, rel)
        joined = " ".join(sorted(_ast_imported_names(path)))
        assert "execute" not in joined, rel
        src = open(path).read()
        for forbidden in ("cross.execute", "place_order", "systemctl",
                          "subprocess", "os.system"):
            assert forbidden not in src, (rel, forbidden)


def test_once_run_imports_no_execution_module_at_runtime(tmp_path, capsys):
    # Drop any execution module an earlier test may have loaded, then prove
    # the CLI --once path itself does not (re)import it.
    for name in [k for k in sys.modules
                 if k == "entropy_arb.cross.execute"
                 or k.startswith("entropy_arb.cross.execute.")]:
        del sys.modules[name]
    now = ts((0, 10, 0))
    view = make_view(now, 10, deadline=ts((0, 30, 0)), arrival=now - 100)
    rc = xdividend.main(["--once", "--out", str(tmp_path), "--tiers", "500"],
                        provider=SeqProvider([view]),
                        now_fn=lambda: float(now), sleep_fn=lambda s: None)
    assert rc == 0
    leaked = [k for k in sys.modules
              if k == "entropy_arb.cross.execute"
              or k.startswith("entropy_arb.cross.execute.")]
    assert leaked == []
