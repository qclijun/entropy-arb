"""Safe-stop helper: config pause edit and the flat/dust/open verdict."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tools.maker_safe_stop import PAUSED_DEPTH, pause_config_text, verdict  # noqa: E402

CFG = "quote:\n  d_cap_bps: 6\n  ahead_depth_min_usd: 1000       # Ondo impactPriceQuoteSize\n  size_usd: 20\n"


def test_pause_rewrites_only_the_depth_value_and_keeps_the_comment():
    text, old = pause_config_text(CFG)
    assert old == 1000
    assert f"  ahead_depth_min_usd: {PAUSED_DEPTH}       # Ondo impactPriceQuoteSize\n" in text
    assert text.replace(str(PAUSED_DEPTH), "1000") == CFG


def test_already_paused_config_is_left_alone():
    paused, _ = pause_config_text(CFG)
    assert pause_config_text(paused) == (paused, None)


def test_missing_or_duplicate_depth_line_is_refused():
    with pytest.raises(ValueError):
        pause_config_text("quote:\n  size_usd: 20\n")
    with pytest.raises(ValueError):
        pause_config_text(CFG + "  ahead_depth_min_usd: 5\n")


def test_verdict_flat_dust_open():
    assert verdict(0.394, -0.394, 100.0, 10.0) == "flat"
    assert verdict(0.394, -0.39, 100.0, 10.0) == "dust"      # $0.40 below the Lighter minimum
    assert verdict(0.394, 0.0, 100.0, 10.0) == "open"        # $39 still to hedge
    assert verdict(-0.2, 0.0, 100.0, 10.0) == "open"
