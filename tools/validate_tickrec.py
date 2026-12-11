"""Validate one UTC day of `tools/tickrec.py` output (ticket 05).

Checks Arcus L2 sequence continuity, rebuilt-top vs bbo consistency, Lighter nonce
continuity, and on-disk size. One streaming pass over each raw file; no JSON is
decoded for unrelated markets. Exits non-zero when bbo match rate is below
--min-rate or no bbo frame could be verified.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import sys
from pathlib import Path
from typing import Any, Iterator, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entropy_arb.cross.arcus_l2 import Rebuilder  # noqa: E402


def _safe_int(v: Any) -> Optional[int]:
    return v if isinstance(v, int) else None


def _iter_day_lines(path: Path) -> Iterator[tuple[int, str]]:
    """Yield (wall_ms, raw_json) without materializing the file.

    Reading line-by-line with gzip avoids both the large decompressed intermediate
    and the old full-json parse of every frame.
    """
    with gzip.open(path, "rt") as f:
        try:
            for line in f:
                wall, _, raw = line.rstrip("\n").split("\t", 2)
                yield int(wall), raw
        except EOFError:
            # The current day's gzip member is still being appended.
            return


def _arcus_frame_is_market(raw: str, market: str) -> bool:
    # tickrec writes compact JSON with this exact key order in ArcusTick.record_snapshot
    # and the exchange sends id before channel. This cheap prefilter keeps unrelated
    # markets out of json.loads; a false positive is harmless, a false negative is not.
    needle = f'"id":"{market}"'
    return needle in raw or f'"id": "{market}"' in raw


def scan_arcus(path: Path, market: str) -> dict[str, Any]:
    counts: dict[str, int] = {}
    first = last = None
    n = 0
    for wall, raw in _iter_day_lines(path):
        first = wall if first is None else min(first, wall)
        last = wall if last is None else max(last, wall)
        if not _arcus_frame_is_market(raw, market):
            continue
        msg = json.loads(raw)
        if msg.get("id") != market:
            continue
        n += 1
        ch, typ = str(msg.get("channel") or ""), str(msg.get("type") or "")
        key = f"{ch}:{typ}"
        counts[key] = counts.get(key, 0) + 1
    return {"frames": dict(sorted(counts.items())), "first_wall_ms": first, "last_wall_ms": last,
            "market_frames": n,
            "l2_deltas": counts.get("l2OrderbookUpdates:channel_data", 0),
            "l2_snapshots": counts.get("l2OrderbookUpdates:subscribed", 0)
            + counts.get("l2OrderbookUpdates:rest_snapshot", 0),
            "bbo_frames": counts.get("bbo:channel_data", 0) + counts.get("bbo:subscribed", 0)}


def verify_arcus_stream(path: Path, market: str, keep: int = 50_000) -> dict[str, Any]:
    """Streaming version of arcus_l2.verify_against_bbo.

    The original helper materializes every event plus the rebuilder's per-frame
    buffer and is convenient for small fixtures. For day files, keep only a bounded
    rolling seq->top table and pending bbo frames, exactly as the acceptance check
    requires. The returned fields match verify_against_bbo.
    """
    rb = Rebuilder(market)
    # Cache only the latest top for each seq. BBO normally arrives immediately
    # after its L2 frame; checking pending entries as each new top arrives avoids
    # the old per-frame O(n) list scan over tens of thousands of pending BBOs.
    tops: dict[int, tuple] = {}
    top_order: list[int] = []
    pending: dict[int, list[tuple]] = {}
    n = ok = unverifiable = 0
    mismatches: list[tuple[int, tuple, tuple]] = []

    def check(seq: int, want: tuple) -> None:
        nonlocal n, ok, unverifiable
        got = tops.get(seq)
        if got is None:
            unverifiable += 1
            return
        n += 1
        if got == want:
            ok += 1
        elif len(mismatches) < 20:
            mismatches.append((seq, want, got))

    for _, raw in _iter_day_lines(path):
        if not _arcus_frame_is_market(raw, market):
            continue
        msg = json.loads(raw)
        if msg.get("id") != market:
            continue
        ch, c = msg.get("channel"), msg.get("contents") or {}
        if ch == "l2OrderbookUpdates":
            if msg.get("type") in ("subscribed", "rest_snapshot"):
                rb.on_snapshot(c)
                if rb.valid and rb.seq is not None:
                    tops[rb.seq] = rb.book.top()
                    top_order.append(rb.seq)
            elif msg.get("type") == "channel_data":
                rb.on_delta(c)
                if rb.valid and rb.seq is not None:
                    tops[rb.seq] = rb.book.top()
                    top_order.append(rb.seq)
            if rb.valid and rb.seq is not None:
                # Usually zero or one pending BBO sequence; avoid the old O(n)
                # pending-list scan for every L2 delta.
                for seq in list(pending):
                    if seq <= rb.seq:
                        for want in pending.pop(seq):
                            check(seq, want)
                if len(top_order) > keep:
                    for old in top_order[:len(top_order) - keep]:
                        tops.pop(old, None)
                    del top_order[:len(top_order) - keep]
        elif ch == "bbo" and msg.get("type") in ("channel_data", "subscribed"):
            seq = _safe_int(c.get("lastSequenceId"))
            if seq is None:
                continue
            bid, ask = c.get("bestBid") or {}, c.get("bestAsk") or {}
            want = tuple(None if v is None else float(v)
                         for v in (bid.get("price"), bid.get("size"), ask.get("price"), ask.get("size")))
            if rb.valid and rb.seq is not None and seq > rb.seq:
                pending.setdefault(seq, []).append(want)
            else:
                check(seq, want)
    unverifiable += sum(len(v) for v in pending.values())
    return {"checked": n, "match": ok, "rate": ok / n if n else float("nan"),
            "unverifiable": unverifiable, "mismatches": mismatches}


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
    counts: dict[str, int] = {}
    nonce: dict[str, int] = {}
    gaps = missing = 0
    first = last = None
    for wall, raw in _iter_day_lines(path):
        first = wall if first is None else min(first, wall)
        last = wall if last is None else max(last, wall)
        # Lighter raw is all one venue; skip JSON for non-book frames unless needed.
        if '"order_book"' not in raw:
            typ = "non_book"
            counts[typ] = counts.get(typ, 0) + 1
            continue
        msg = json.loads(raw)
        typ = str(msg.get("type") or "")
        counts[typ] = counts.get(typ, 0) + 1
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
    updates = counts.get("update/order_book", 0)
    return {"frames": dict(sorted(counts.items())), "first_wall_ms": first, "last_wall_ms": last,
            "updates": updates, "gap_events": gaps, "missing_nonces": missing,
            "gap_rate": missing / (missing + updates) if missing + updates else None}


def validate_day(out: Path, day: str, market: str, min_rate: float) -> dict[str, Any]:
    root = out / day
    arcus_raw = root / "arcus.raw.tsv.gz"
    lighter_raw = root / "lighter.raw.tsv.gz"
    if not arcus_raw.exists():
        raise SystemExit(f"missing {arcus_raw}")
    arcus_gaps = read_gap_csv(root / "arcus.l2gaps.csv", market)
    arcus = {"bbo_verify": verify_arcus_stream(arcus_raw, market)}
    arcus["gap_events"] = arcus_gaps["events"]
    arcus["missing_sequences"] = arcus_gaps["missing"]
    # The streaming verifier already visits every relevant frame; a second full
    # pass for display-only channel counts would double runtime on day files.
    arcus["l2_deltas"] = None
    arcus["gap_rate"] = None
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
