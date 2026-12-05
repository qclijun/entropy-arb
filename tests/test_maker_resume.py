"""Resume helper: depth restore edit and the read-only latched-risk rule."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker.core import latched_risk  # noqa: E402
from entropy_arb.maker.ledger import Ledger as RwLedger  # noqa: E402
from tools.maker_resume import latched, resume_config_text  # noqa: E402
from tools.maker_safe_stop import Ledger, pause_config_text  # noqa: E402

CFG = "quote:\n  ahead_depth_min_usd: 1000       # Ondo impactPriceQuoteSize\n  size_usd: 20\n"


def test_resume_undoes_the_pause_exactly():
    paused, _ = pause_config_text(CFG)
    text, old = resume_config_text(paused, 1000)
    assert text == CFG and old >= 1e15


def test_resume_refuses_a_non_quoting_depth():
    with pytest.raises(ValueError):
        resume_config_text(CFG, 1e15)
    with pytest.raises(ValueError):
        resume_config_text(CFG, 0)


def test_latched_matches_the_core_rule(tmp_path):
    path = str(tmp_path / "l.db")
    led = RwLedger(path)
    led.append("risk_level", ts=1.0, level="L2", trigger="api_errors", active=True)
    led.append("risk_level", ts=2.0, level="L1", trigger="stale_book", active=True)
    assert [e["trigger"] for e in latched(Ledger(path))] == ["api_errors"]
    assert len(latched_risk(led)) == 1
    led.append("risk_ack", ts=3.0, cleared=["api_errors"])
    assert latched(Ledger(path)) == [] == latched_risk(led)
    led.append("risk_level", ts=4.0, level="HALT", trigger="x", active=True)
    assert len(latched(Ledger(path))) == 1 == len(latched_risk(led))
