"""Validate one UTC day of `tools/tickrec.py` output (ticket 05).

Checks Arcus L2 sequence continuity, rebuilt-top vs bbo consistency, Lighter nonce
continuity, and on-disk size. The command is read-only and exits non-zero when the
bbo match rate is below --min-rate or no bbo frame could be verified.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entropy_arb.cross.arcus_l2 import verify_against_bbo  # noqa: E402


def raw_frames(path: Path) -> Iterator[tuple[int, dict]]:
    """Yield (wall_ms, json frame) from a tickrec raw TSV.gz; tolerate an open gzip member."""
    try:
        with gzip.open(path, "rt") as f:
            for line in f:
                wall, _, raw = line.rstrip("\n").split("\t", 2)
                yield int(wall), json.loads(raw)
    except EOFError:  # the current day's file is still being appended
        return


def scan_arcus(path: Path, market: str) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    first = last = None
    for wall, msg in raw_frames(path):
        first = wall if first is None else min(first, wall)
        last = wall if last is None else max(last, wall)
        if msg.get("id") != market:
            continue
        ch, typ = str(msg.get("channel") or ""), str(msg.get("type") or "")
        counts[f"{ch}:{typ}"] += 1
    return {"frames": dict(sorted(counts.items())), "first_wall_ms": first, "last_wall_ms": last,
            "l2_deltas": counts["l2OrderbookUpdates:channel_data"],
            "l2_snapshots": counts["l2OrderbookUpdates:subscribed"] + counts["l2OrderbookUpdates:rest_snapshot"],
            "bbo_frames": counts["bbo:channel_data"] + counts["bbo:subscribed"]}


def read_gap_csv(path: Path, market: str | None = None) -> dict[str, Any]:
    if not path.exists():
        return {"events": 0, "missing": 0}
    events = missing = 0
    with path.open() as f:
        for row in csv.DictReader(f):
            if market is not None and row.get("market") != market:
                continue
            events += 1
            try:
                missing += max(0, int(row["got"]) - int(row["expected"]))
            except (KeyError, TypeError, ValueError):
                pass
    return {"events": events, "missing": missing}


def scan_lighter(path: Path) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    nonce: dict[str, int] = {}
    gaps = missing = 0
    first = last = None
    for wall, msg in raw_frames(path):
        first = wall if first is None else min(first, wall)
        last = wall if last is None else max(last, wall)
        typ = str(msg.get("type") or "")
        counts[typ] += 1
        if typ not in ("subscribed/order_book", "update/order_book"):
            continue
        ch = str(msg.get("channel") or "")
        ob = msg.get("order_book") or {}
        if typ == "subscribed/order_book":
            if ob.get("nonce") is not None:
                nonce[ch] = int(ob["nonce"])
            continue
        prev, begin, end = nonce.get(ch), ob.get("begin_nonce"), ob.get("nonce")
        if prev is not None and begin is not None and int(begin) > prev + 1:
            gaps += 1
            missing += int(begin) - prev - 1
        if end is not None:
            nonce[ch] = int(end)
    updates = counts["update/order_book"]
    return {"frames": dict(sorted(counts.items())), "first_wall_ms": first, "last_wall_ms": last,
            "updates": updates, "gap_events": gaps, "missing_nonces": missing,
            "gap_rate": missing / (missing + updates) if missing + updates else None}


def validate_day(out: Path, day: str, market: str, min_rate: float) -> dict[str, Any]:
    root = out / day
    arcus_raw = root / "arcus.raw.tsv.gz"
    lighter_raw = root / "lighter.raw.tsv.gz"
    if not arcus_raw.exists():
        raise SystemExit(f"missing {arcus_raw}")
    arcus = scan_arcus(arcus_raw, market)
    arcus_gaps = read_gap_csv(root / "arcus.l2gaps.csv", market)
    arcus["gap_events"] = arcus_gaps["events"]
    arcus["missing_sequences"] = arcus_gaps["missing"]
    denom = arcus_gaps["missing"] + arcus["l2_deltas"]
    arcus["gap_rate"] = arcus_gaps["missing"] / denom if denom else None
    arcus["bbo_verify"] = verify_against_bbo([str(arcus_raw)], market)
    lighter = scan_lighter(lighter_raw) if lighter_raw.exists() else {"missing_file": True}
    files = {p.name: p.stat().st_size for p in sorted(root.glob("*")) if p.is_file()}
    return {"date": day, "market": market, "directory": str(root), "files": files,
            "total_bytes": sum(files.values()), "arcus": arcus, "lighter": lighter,
            "min_bbo_rate": min_rate,
            "pass": bool(arcus["bbo_verify"]["checked"] and arcus["bbo_verify"]["rate"] >= min_rate)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=ROOT / "logs" / "ticks-ant")
    ap.add_argument("--date", required=True, help="UTC date, YYYY-MM-DD")
    ap.add_argument("--market", default="ANT-USD")
    ap.add_argument("--min-rate", type=float, default=0.999)
    args = ap.parse_args()
    report = validate_day(args.out, args.date, args.market, args.min_rate)
    print(json.dumps(report, indent=2, sort_keys=True))
    raise SystemExit(0 if report["pass"] else 1)


if __name__ == "__main__":
    main()
