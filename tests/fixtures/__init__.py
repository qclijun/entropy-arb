"""Sanitized verbatim mainnet API fixtures and strict schema-checked cloner."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, Mapping

FIXTURE_PATH = Path(__file__).resolve().parent / "spy_recorded_responses.json"


def load_spy_fixtures() -> Dict[str, Any]:
    """Load deep-copied verbatim mainnet response payloads for Arcus SPY-USD and Lighter RH SPY."""
    return copy.deepcopy(json.loads(FIXTURE_PATH.read_text()))


def clone_recorded(template: Mapping[str, Any], **overrides: Any) -> Dict[str, Any]:
    """Clone a recorded API payload while rejecting overrides for non-existent fields."""
    unknown = set(overrides) - set(template)
    if unknown:
        raise KeyError(
            f"unrecorded field override(s) {sorted(unknown)} not present in recorded schema {sorted(template)}"
        )
    out = copy.deepcopy(dict(template))
    out.update(copy.deepcopy(dict(overrides)))
    return out
