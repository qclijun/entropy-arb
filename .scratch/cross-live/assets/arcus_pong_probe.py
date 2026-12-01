#!/usr/bin/env python3
"""Ticket 11 probe: does an app-level pong queue behind book frames on a backlogged arcus socket?
One socket, N markets (33 = overloaded in the evening), {"type":"ping"} every 0.5s. Per second prints
exchange-clock age (now - newest contents.timestamp seen) and the age of the newest answered ping's send time.
If pong is in order with data, the two move together under backlog.
    .venv/bin/python .scratch/cross-live/assets/arcus_pong_probe.py [seconds] [n_markets] [market ...]
"""
import asyncio, json, re, sys, time
from pathlib import Path
from websockets.asyncio.client import connect

IDS = sys.argv[3:] or [l.strip() for l in (Path(__file__).parent / "arcus_ids.txt").read_text().splitlines() if l.strip()]
TS = re.compile(r'"timestamp":(\d+)')


async def main(secs, n):
    clock = [0.0]; pong = [0.0]; sent = []; rows = []
    async with connect("wss://api.arcus.xyz/v1/ws", open_timeout=15, max_size=2**24,
                       ping_interval=None) as ws:
        for i in IDS[:n]:
            await ws.send(json.dumps({"type": "subscribe", "channel": "l2Orderbook", "id": i, "nLevels": 20}))
            await asyncio.sleep(0.02)

        async def pinger():
            while True:
                sent.append(time.time()); await ws.send('{"type":"ping"}'); await asyncio.sleep(0.5)

        async def sampler():
            while True:
                await asyncio.sleep(1); now = time.time()
                if clock[0] and pong[0]:
                    rows.append((now - clock[0], now - pong[0]))
                    print(f"{time.strftime('%T')} exch_age={(now - clock[0]) * 1e3:7.0f}ms pong_age={(now - pong[0]) * 1e3:7.0f}ms", flush=True)

        tasks = [asyncio.create_task(pinger()), asyncio.create_task(sampler())]
        end = time.time() + secs
        try:
            while time.time() < end:
                raw = await asyncio.wait_for(ws.recv(), 30)
                if raw == '{"type":"pong"}':
                    pong[0] = sent.pop(0)            # pongs answer pings in order
                else:
                    m = TS.search(raw)
                    if m and raw.startswith('{"type":"channel_data"'):
                        clock[0] = max(clock[0], int(m.group(1)) / 1e6)
        finally:
            for t in tasks:
                t.cancel()
    import statistics as st
    a, b = zip(*rows)
    print(f"n={len(rows)} exch p50={st.median(a)*1e3:.0f} max={max(a)*1e3:.0f}  pong p50={st.median(b)*1e3:.0f} max={max(b)*1e3:.0f}"
          f"  corr={st.correlation(a, b):.2f}")
    both = [min(x, y) for x, y in rows]                     # the collector's clock: newest of the two
    print(f"  >1s: exchange stamps only {sum(x > 1 for x in a) / len(a):.0%}, with pongs {sum(x > 1 for x in both) / len(both):.0%}")


asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 120, int(sys.argv[2]) if len(sys.argv) > 2 else 33))
