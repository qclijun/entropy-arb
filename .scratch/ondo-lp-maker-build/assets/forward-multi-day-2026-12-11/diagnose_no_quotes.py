"""Classify a centered 30-minute sample of every DRAM no_quotes cell."""
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
FORWARD = ROOT / ".scratch/ondo-lp-maker-build/assets/forward-2026-12-08"
sys.path[:0] = [str(ROOT), str(FORWARD)]
import forward as F  # noqa: E402
from entropy_arb.maker import strategy  # noqa: E402

with (F.OUT / "results.json").open() as f:
    cells = [r for r in json.load(f)
             if r["symbol"] == "DRAM" and r["status"] in ("no_quotes", "data_gap")]
original = strategy._side
reasons: Counter[str] = Counter()


def counted_side(*args, **kwargs):
    quote, reason = original(*args, **kwargs)
    if reason:
        reasons[reason] += 1
    return quote, reason


strategy._side = counted_side  # type: ignore[assignment]
out = []
for cell in cells:
    reasons = Counter()
    day, session = cell["day"], cell["session"]
    start, end = F.SESSIONS[day][session]
    t0 = (start + end) / 2 - 1800 / 2
    t1 = t0 + 1800
    try:
        result = F.replay(("DRAM", day, session, t0, t1, "-diagnose-all"))
    except F.DataGapError as exc:
        out.append({"day": day, "session": session, "sample_minutes": 30,
                    "status": "data_gap", "error": str(exc)})
        continue
    path = result[1]
    rep = result[2]
    out.append({"day": day, "session": session, "sample_minutes": 30, "status": "sampled",
                "fills": rep.fills, "places": rep.places, "reasons": dict(reasons)})
    path.unlink()
print(json.dumps(out, indent=2))
