"""Validate one UTC day of `tools/tickrec.py` output (ticket 05).

Checks Arcus L2 sequence continuity, rebuilt-top vs bbo consistency, Lighter nonce
continuity, and on-disk size. One streaming pass over each raw file; no JSON is
decoded for unrelated markets. Exits non-zero when bbo match rate is below
--min-rate or no bbo frame could be verified.
"""
from __future__ import annotations

import argparse
from collections import deque
import csv
import gzip
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entropy_arb.cross.arcus_l2 import Rebuilder  # noqa: E402


def _safe_int(v: Any) -> Optional[int]:
    return v if isinstance(v, int) else None


def _iter_day_lines(path: Path) -> Iterator[tuple[int, str]]:
    """Yield (wall_ms, raw_json) without materializing the file.

    Uses `gzip -dc` in a subprocess when available so C decompression runs on its
    own core, falling back to Python's `gzip` module otherwise.
    """
    if not path.exists():
        raise FileNotFoundError(path)
    gzip_bin = shutil.which("gzip")
    if gzip_bin:
        proc = subprocess.Popen(
            [gzip_bin, "-dc", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1 << 20,
        )
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                wall, _, raw = line.rstrip("\n").split("\t", 2)
                yield int(wall), raw
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            proc.wait()
        return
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


def verify_arcus_days(
    day_paths: Sequence[tuple[str, Path]], market: str, keep: int = 50_000
) -> dict[str, dict[str, Any]]:
    """Stream multiple days in order with a single continuous Rebuilder and seq->top cache."""
    rb = Rebuilder(market)
    tops: dict[int, tuple] = {}
    top_order: deque[int] = deque()
    pending: dict[int, list[tuple[str, tuple]]] = {}
    per_day: dict[str, dict[str, Any]] = {}

    def ensure_day(day: str) -> dict[str, Any]:
        return per_day.setdefault(
            day,
            {"checked": 0, "match": 0, "unverifiable": 0, "mismatches": [],
             "l2_deltas": 0, "l2_snapshots": 0, "holes": 0},
        )

    def check(day: str, seq: int, want: tuple) -> None:
        st = ensure_day(day)
        got = tops.get(seq)
        if got is None:
            st["unverifiable"] += 1
            return
        st["checked"] += 1
        if got == want:
            st["match"] += 1
        elif len(st["mismatches"]) < 20:
            st["mismatches"].append((seq, want, got))

    for day, path in day_paths:
        st = ensure_day(day)
        for _, raw in _iter_day_lines(path):
            if not _arcus_frame_is_market(raw, market):
                continue
            if '"l2OrderbookUpdates"' not in raw and '"bbo"' not in raw:
                continue
            msg = json.loads(raw)
            if msg.get("id") != market:
                continue
            ch, c = msg.get("channel"), msg.get("contents") or {}
            if ch == "l2OrderbookUpdates":
                typ = msg.get("type")
                prev_holes = rb.holes
                if typ in ("subscribed", "rest_snapshot"):
                    st["l2_snapshots"] += 1
                    rb.on_snapshot(c, reset=(typ == "subscribed"))
                elif typ == "channel_data":
                    st["l2_deltas"] += 1
                    rb.on_delta(c)
                if rb.holes > prev_holes:
                    st["holes"] += rb.holes - prev_holes
                if rb.top_reliable and rb.seq is not None:
                    tops[rb.seq] = rb.book.top()
                    top_order.append(rb.seq)
                    if pending:
                        for seq in list(pending):
                            if seq <= rb.seq:
                                for bbo_day, want in pending.pop(seq):
                                    check(bbo_day, seq, want)
                    while len(top_order) > keep:
                        tops.pop(top_order.popleft(), None)
            elif ch == "bbo" and msg.get("type") in ("channel_data", "subscribed"):
                bbo_seq = _safe_int(c.get("lastSequenceId"))
                if bbo_seq is None:
                    continue
                bid, ask = c.get("bestBid") or {}, c.get("bestAsk") or {}
                want = tuple(None if v is None else float(v)
                             for v in (bid.get("price"), bid.get("size"), ask.get("price"), ask.get("size")))
                if rb.valid and rb.seq is not None and bbo_seq > rb.seq:
                    pending.setdefault(bbo_seq, []).append((day, want))
                else:
                    check(day, bbo_seq, want)

    for entries in pending.values():
        for bbo_day, _ in entries:
            ensure_day(bbo_day)["unverifiable"] += 1

    out: dict[str, dict[str, Any]] = {}
    for day, _ in day_paths:
        st = ensure_day(day)
        n, ok = st["checked"], st["match"]
        out[day] = {
            "bbo_verify": {
                "checked": n,
                "match": ok,
                "rate": ok / n if n else float("nan"),
                "unverifiable": st["unverifiable"],
                "mismatches": st["mismatches"],
            },
            "l2_deltas": st["l2_deltas"],
            "l2_snapshots": st["l2_snapshots"],
            "holes": st["holes"],
        }
    return out


def verify_arcus_stream(path: Path, market: str, keep: int = 50_000) -> dict[str, Any]:
    """Streaming version of arcus_l2.verify_against_bbo for a single day file."""
    key = path.parent.name or "day"
    return verify_arcus_days([(key, path)], market, keep=keep)[key]["bbo_verify"]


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


def scan_lighter_days(day_paths: Sequence[tuple[str, Path]]) -> dict[str, dict[str, Any]]:
    """Scan multiple Lighter raw files in order while carrying channel nonce state across days."""
    nonce: dict[str, int] = {}
    out: dict[str, dict[str, Any]] = {}
    for day, path in day_paths:
        counts: dict[str, int] = {}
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
        out[day] = {
            "frames": dict(sorted(counts.items())),
            "first_wall_ms": first,
            "last_wall_ms": last,
            "updates": updates,
            "gap_events": gaps,
            "missing_nonces": missing,
            "gap_rate": missing / (missing + updates) if missing + updates else None,
        }
    return out


def scan_lighter(path: Path) -> dict[str, Any]:
    key = path.parent.name or "day"
    return scan_lighter_days([(key, path)])[key]


def validate_day(out: Path, day: str, market: str, min_rate: float) -> dict[str, Any]:
    root = out / day
    arcus_raw = root / "arcus.raw.tsv.gz"
    lighter_raw = root / "lighter.raw.tsv.gz"
    if not arcus_raw.exists():
        raise SystemExit(f"missing {arcus_raw}")
    arcus_gaps = read_gap_csv(root / "arcus.l2gaps.csv", market)
    arcus: dict[str, Any] = {"bbo_verify": verify_arcus_stream(arcus_raw, market)}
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


def validate_days(
    out: Path, days: Sequence[str], market: str, min_rate: float, include_lighter: bool = True
) -> dict[str, Any]:
    """Validate multiple UTC days in chronological order with cross-day book/nonce continuity."""
    if not days:
        raise SystemExit("no dates specified")
    arcus_paths: list[tuple[str, Path]] = []
    lighter_paths: list[tuple[str, Path]] = []
    for day in days:
        root = out / day
        arcus_raw = root / "arcus.raw.tsv.gz"
        if not arcus_raw.exists():
            raise SystemExit(f"missing {arcus_raw}")
        arcus_paths.append((day, arcus_raw))
        lighter_raw = root / "lighter.raw.tsv.gz"
        if include_lighter and lighter_raw.exists():
            lighter_paths.append((day, lighter_raw))

    arcus_by_day = verify_arcus_days(arcus_paths, market)
    lighter_by_day = scan_lighter_days(lighter_paths) if include_lighter and lighter_paths else {}

    per_day: dict[str, dict[str, Any]] = {}
    for day in days:
        root = out / day
        arcus_gaps = read_gap_csv(root / "arcus.l2gaps.csv", market)
        arcus_day = arcus_by_day[day]
        l2_deltas = arcus_day["l2_deltas"]
        missing = arcus_gaps["missing"]
        denom = missing + l2_deltas
        arcus = {
            "bbo_verify": arcus_day["bbo_verify"],
            "gap_events": arcus_gaps["events"],
            "missing_sequences": missing,
            "l2_deltas": l2_deltas,
            "l2_snapshots": arcus_day["l2_snapshots"],
            "holes": arcus_day["holes"],
            "gap_rate": missing / denom if denom else None,
        }
        lighter = lighter_by_day.get(day, {"missing_file": True}) if include_lighter else {"skipped": True}
        files = {p.name: p.stat().st_size for p in sorted(root.glob("*")) if p.is_file()}
        per_day[day] = {
            "date": day,
            "market": market,
            "directory": str(root),
            "files": files,
            "total_bytes": sum(files.values()),
            "arcus": arcus,
            "lighter": lighter,
            "min_bbo_rate": min_rate,
            "pass": bool(arcus["bbo_verify"]["checked"] and arcus["bbo_verify"]["rate"] >= min_rate),
        }
    return {
        "dates": list(days),
        "market": market,
        "min_bbo_rate": min_rate,
        "days": per_day,
        "pass": all(d["pass"] for d in per_day.values()),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=ROOT / "logs" / "ticks-ant")
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--date", help="single UTC date, YYYY-MM-DD")
    grp.add_argument("--dates", help="comma-separated UTC dates, YYYY-MM-DD,YYYY-MM-DD")
    ap.add_argument("--market", default="ANT-USD")
    ap.add_argument("--min-rate", type=float, default=0.999)
    ap.add_argument("--skip-lighter", action="store_true", help="skip lighter raw scan (with --dates)")
    args = ap.parse_args()
    if args.date:
        report = validate_day(args.out, args.date, args.market, args.min_rate)
    else:
        days = [d.strip() for d in args.dates.split(",") if d.strip()]
        report = validate_days(args.out, days, args.market, args.min_rate, include_lighter=not args.skip_lighter)
    print(json.dumps(report, indent=2, sort_keys=True))
    raise SystemExit(0 if report["pass"] else 1)


if __name__ == "__main__":
    main()
