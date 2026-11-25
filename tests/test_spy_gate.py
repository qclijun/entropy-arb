"""SPY replay gate (ticket 07): invariant harness and the one-command scenario run."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.config import load_spy_config  # noqa: E402
from entropy_arb.maker.spy_gate import SEGMENTS, Harness, load_segment, render_report, run_all  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
DEPTH = os.path.join(ROOT, "logs", "spy-depth.csv")
needs_depth = pytest.mark.skipif(not os.path.exists(DEPTH), reason="sampled depth not present")


def _cfg():
    return load_spy_config(os.path.join(ROOT, "spy-maker.example.yaml"))[0]


@needs_depth
def test_harness_flags_ledger_drift_double_sides_and_sends_under_halt():
    h = Harness(_cfg(), load_segment(DEPTH, SEGMENTS["rth"]), SEGMENTS["rth"][0])
    h.advance(30)
    assert h.problems == {}
    h.arcus.inject_position(h.market, 0.5)  # venue moves, ledger does not
    h.step()
    assert any(k.startswith("ledger_drift:arcus") for k in h.problems)

    h2 = Harness(_cfg(), load_segment(DEPTH, SEGMENTS["rth"]), SEGMENTS["rth"][0])
    h2.advance(30)
    h2.arcus.liquidating = True  # HALT
    h2.step()
    h2.arcus.liquidating = False  # HALT latches: clearing the venue state changes nothing
    before = len(h2.rh._orders)
    h2.arcus.inject_fill(h2.market, "buy", 700.0, 1.0)  # exposure the hedger would chase
    h2.step()
    assert len(h2.rh._orders) == before and "send_under_halt" not in h2.problems


@needs_depth
def test_all_scenarios_pass_and_report_renders():
    results, rate = run_all(_cfg(), DEPTH)
    failed = {r.name: r.problems for r in results if not r.ok}
    assert failed == {}
    assert len(results) >= 25 and rate["max_rh_sends_per_min"] <= 60
    text = render_report(results, rate, _cfg())
    assert "PASS" in text and "rh_per_sec" in text
