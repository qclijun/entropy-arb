#!/usr/bin/env python3
"""Snapshot Gate's public deposit / withdrawal flags every `--every` seconds.

Gate is the only venue in the anomaly-spread study that publishes them without a key, and
only as a current snapshot, so history exists only if we keep it. One JSON line per
snapshot, appended to <out>/<YYYY-MM-DD>.jsonl.gz (UTC day; gzip members concatenate):

    {"ts": 1796694000, "n": 5734, "flagged": {"PEPE": ["deposit_disabled"], ...}}

Coins with no flag set are left out; `n` is how many coins the snapshot covered.
"""
from __future__ import annotations

import argparse
import gzip
import json
import time
import urllib.request
from pathlib import Path

URL = "https://api.gateio.ws/api/v4/spot/currencies"
FLAGS = ("deposit_disabled", "withdraw_disabled", "withdraw_delayed", "trade_disabled", "delisted")


def flagged(coins: list[dict]) -> dict[str, list[str]]:
    out = {}
    for c in coins:
        on = [f for f in FLAGS if c.get(f)]
        if on:
            out[c["currency"]] = on
    return out


def snapshot(out: Path) -> int:
    with urllib.request.urlopen(URL, timeout=30) as r:
        coins = json.load(r)
    now = int(time.time())
    out.mkdir(parents=True, exist_ok=True)
    with gzip.open(out / f"{time.strftime('%Y-%m-%d', time.gmtime(now))}.jsonl.gz", "at") as f:
        f.write(json.dumps({"ts": now, "n": len(coins), "flagged": flagged(coins)}) + "\n")
    return len(coins)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "logs" / "gate-currencies")
    ap.add_argument("--every", type=int, default=600)
    args = ap.parse_args()
    while True:
        try:
            print(f"snapshot: {snapshot(args.out)} coins", flush=True)
        except Exception as e:          # one failed poll is a gap in history, not a reason to stop
            print(f"snapshot failed: {e!r}", flush=True)
        time.sleep(args.every - time.time() % args.every)


if __name__ == "__main__":
    main()
