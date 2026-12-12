"""H1 latency-sensitivity screen (maker-edge 08): ALO on Arcus ANT + Lighter hedge, per UTC day.

Screening only (02 §0): local recordings; verdicts use VPS data. Every config run counts toward
N_trials (11). One worker process per latency; each parses the day once and drives all its configs.

    .venv/bin/python tools/h1screen.py logs/ticks-ant/2026-12-10 --latency-ms 5,20,50,100,300
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entropy_arb.cross.arcus_l2 import events  # noqa: E402
from entropy_arb.cross.h1 import LighterTops, Params, run_all  # noqa: E402

ARCUS_FUNDING_H = 5.1e-6      # ANT fundingRate, GET /v1/markets 2026-12-09 (01-sources)


def one(day: str, latency_ms: float, queues: list, ks: list, sample_seed=None) -> list:
    lt = LighterTops([f"{day}/lighter.ANT.csv"])
    params = [Params(latency_us=int(latency_ms * 1000), queue=q, k=k,
                     arcus_funding_h=ARCUS_FUNDING_H, lighter_funding_h=ARCUS_FUNDING_H,
                     sample_seed=sample_seed)
              for q in queues for k in ks]   # shortcut: Lighter funding assumed = Arcus; read it from Lighter once it matters
    runs, end = run_all(events([f"{day}/arcus.raw.tsv.gz"], "ANT-USD"), params, lt)
    return [{"day": Path(day).name, "latency_ms": latency_ms, "queue": r.p.queue, "k": r.p.k,
             **{k: round(v, 4) for k, v in r.split(end, lt).items()}} for r in runs]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("days", nargs="+")
    ap.add_argument("--latency-ms", default="5,20,50,100,300")
    ap.add_argument("--queues", default="averse,prop")
    ap.add_argument("--k", default="0,1")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--sampled-seed", type=int, default=None,
                    help="draw feed/entry/cancel delays lognormally around each latency (07)")
    a = ap.parse_args()
    lats = [float(x) for x in a.latency_ms.split(",")]
    queues, ks = a.queues.split(","), [float(x) for x in a.k.split(",")]
    jobs = [(d, l) for d in a.days for l in lats]
    with ProcessPoolExecutor(max_workers=min(len(jobs), 5)) as pool:
        rows = [r for res in pool.map(one, *zip(*jobs), [queues] * len(jobs), [ks] * len(jobs),
                                      [a.sampled_seed] * len(jobs)) for r in res]
    for r in rows:
        print(json.dumps(r, ensure_ascii=False))
    if a.out:
        a.out.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


if __name__ == "__main__":
    main()
