"""Scanner symbol matching across venue naming conventions."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from scan import canon  # noqa: E402


def test_canon_strips_dex_prefix_and_resolves_aliases():
    assert canon("io:NVDA") == canon("xyz:NVDA") == canon("NVDA") == "NVDA"
    assert canon("io:OAI") == canon("OPENAI") == "OPENAI"
    assert canon("io:ANTH") == canon("ANTHROPIC") == "ANTHROPIC"
