"""Reproduce ticket 18 raw-stream coverage and Lighter nonce checks for 12-07..12-10."""
import datetime as dt
import gzip
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from tools.validate_tickrec import scan_lighter  # noqa: E402
SOURCES = {"ticks": ["SNDK"], "ticks-candidates": ["AMD", "XAG", "CRCL", "DRAM"]}
DAYS = [f"2026-12-{day:02}" for day in range(7, 11)]
results = []
for directory, symbols in SOURCES.items():
    for day in DAYS:
        root = ROOT / "logs" / directory / day
        start = dt.datetime.fromisoformat(day).replace(tzinfo=dt.UTC).timestamp() * 1000
        stats = {symbol: {"frames": 0, "first_wall_ms": 0, "last_wall_ms": 0,
                          "max_wall_gap_ms": 0} for symbol in symbols}
        with gzip.open(root / "ondo.raw.tsv.gz", "rt") as f:
            for line in f:
                wall_text, _, raw = line.rstrip("\n").split("\t", 2)
                if '"depthBooksPerps"' not in raw:
                    continue
                wall = int(wall_text)
                msg = json.loads(raw)
                if msg.get("type") != "update":
                    continue
                for book in msg.get("data") or []:
                    symbol = str(book.get("market") or "").removesuffix("-USD.P")
                    if symbol not in stats:
                        continue
                    row = stats[symbol]
                    row["frames"] += 1
                    if row["frames"] == 1:
                        row["first_wall_ms"] = wall
                    else:
                        row["max_wall_gap_ms"] = max(row["max_wall_gap_ms"], wall - row["last_wall_ms"])
                    row["last_wall_ms"] = wall
        lighter = scan_lighter(root / "lighter.raw.tsv.gz")
        for symbol, row in stats.items():
            complete = (row["frames"] > 0 and row["first_wall_ms"] <= start + 1000
                        and row["last_wall_ms"] >= start + 86400_000 - 1000)
            ok = (complete and row["max_wall_gap_ms"] <= 300_000
                  and lighter["gap_events"] == 0 and lighter["missing_nonces"] == 0)
            results.append({"date": day, "source": directory, "symbol": symbol,
                            "ondo": row, "lighter_gaps": lighter["gap_events"],
                            "lighter_missing_nonces": lighter["missing_nonces"], "pass": ok})
print(json.dumps(results, indent=2))
raise SystemExit(0 if all(row["pass"] for row in results) else 1)
