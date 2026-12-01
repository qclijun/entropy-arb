#!/usr/bin/env python3
"""Evening arcus delivery-lag test: is the backlog per socket or total bandwidth?

Phases run one after another (they would compete for the same path if run together),
each with a light ANT-only control socket alongside:
  A  33 markets, 1 socket, nLevels 20   (what entropy-xcollect does)
  B  33 markets, 4 sockets, nLevels 20  (split: helps if the limit is per connection)
  C  33 markets, 1 socket, nLevels 10   (less data: helps if the limit is bandwidth)
  A2 repeat of A                        (drift check)
Lag = arrival time - the frame's exchange `contents.timestamp`, on ANT-USD frames.
    .venv/bin/python .scratch/cross-live/assets/arcus_lag_test.py [phase_seconds]
"""
import asyncio
import json
import sys
import time
from pathlib import Path

from websockets.asyncio.client import connect

HERE = Path(__file__).resolve().parent
IDS = [l.strip() for l in (HERE / "arcus_ids.txt").read_text().splitlines() if l.strip()]
URL = "wss://api.arcus.xyz/v1/ws"


async def sock(ids, levels, secs, lags, counts):
    try:
        async with connect(URL, open_timeout=15, max_size=2**24, ping_interval=15, ping_timeout=15) as ws:
            for i in ids:
                await ws.send(json.dumps({"type": "subscribe", "channel": "l2Orderbook", "id": i, "nLevels": levels}))
                await asyncio.sleep(0.02)
            end = time.time() + secs
            while time.time() < end:
                raw = await asyncio.wait_for(ws.recv(), 20)
                now = time.time()
                counts[0] += 1
                counts[1] += len(raw)
                if raw.startswith('{"type":"channel_data","channel":"l2Orderbook","id":"ANT-USD"'):
                    lags.append(now - json.loads(raw)["contents"]["timestamp"] / 1e6)
    except Exception as e:  # a dropped socket is itself a result
        counts[2] += 1
        print(f"    socket error: {type(e).__name__}: {e}", flush=True)


def fmt(label, lags, counts, secs):
    if not lags:
        return f"  {label:8s} no ANT frames, errors={counts[2]}"
    v = sorted(lags)
    q = lambda x: v[int(x * (len(v) - 1))] * 1e3  # noqa: E731
    return (f"  {label:8s} frames/s={counts[0] / secs:6.1f} KB/s={counts[1] / secs / 1024:6.0f} ANT n={len(v):4d} "
            f"lag ms p50={q(.5):6.0f} p90={q(.9):6.0f} p99={q(.99):6.0f} max={v[-1] * 1e3:6.0f} errors={counts[2]}")


async def phase(name, groups, levels, secs):
    test_l, test_c, ctl_l, ctl_c = [], [0, 0, 0], [], [0, 0, 0]
    await asyncio.gather(sock(["ANT-USD"], 20, secs, ctl_l, ctl_c),
                         *(sock(g, levels, secs, test_l, test_c) for g in groups))
    print(f"{time.strftime('%H:%M:%S')} phase {name}: {len(IDS)} markets / {len(groups)} socket(s), nLevels {levels}", flush=True)
    print(fmt("test", test_l, test_c, secs), flush=True)
    print(fmt("control", ctl_l, ctl_c, secs), flush=True)


async def main(secs, splits):
    print(f"start {time.strftime('%F %T')}, {len(IDS)} markets, {secs:g}s per phase", flush=True)
    if not splits:
        split = [IDS[i::4] for i in range(4)]
        await phase("A", [IDS], 20, secs)
        await phase("B", split, 20, secs)
        await phase("C", [IDS], 10, secs)
        await phase("A2", [IDS], 20, secs)
    for k in splits:  # extra phases: k markets per socket
        await phase(f"per{k}", [IDS[i:i + k] for i in range(0, len(IDS), k)], 20, secs)


if __name__ == "__main__":
    # usage: arcus_lag_test.py [phase_seconds] [markets_per_socket ...]
    asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 300, [int(k) for k in sys.argv[2:]]))
