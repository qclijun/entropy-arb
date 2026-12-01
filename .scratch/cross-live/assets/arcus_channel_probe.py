#!/usr/bin/env python3
"""Ticket 11 probe: which public arcus ws messages carry exchange time without book traffic?
Sends candidate subscribes / pings on one socket, prints every distinct reply shape (first 300 chars).
    .venv/bin/python .scratch/cross-live/assets/arcus_channel_probe.py [seconds]
"""
import asyncio, json, sys, time
from websockets.asyncio.client import connect

URL = "wss://api.arcus.xyz/v1/ws"
CHANNELS = ["trades", "ticker", "tickers", "markets", "bbo", "mids", "allMids", "heartbeat",
            "time", "status", "funding", "candles", "oracle", "markPrice", "stats"]


async def main(secs):
    seen = {}
    async with connect(URL, open_timeout=15, max_size=2**24) as ws:
        for msg in ([{"type": "ping"}, {"op": "ping"}, {"method": "ping"}]
                    + [{"type": "subscribe", "channel": c, "id": "ANT-USD"} for c in CHANNELS]
                    + [{"type": "subscribe", "channel": c} for c in CHANNELS]):
            await ws.send(json.dumps(msg))
            await asyncio.sleep(0.05)
        end = time.time() + secs
        while time.time() < end:
            try:
                raw = await asyncio.wait_for(ws.recv(), end - time.time())
            except asyncio.TimeoutError:
                break
            try:
                d = json.loads(raw); key = (d.get("type"), d.get("channel"), d.get("id"))
            except Exception:
                key = ("raw", raw[:40], None)
            seen.setdefault(key, [0, raw[:300]])[0] += 1
    for k, (n, ex) in sorted(seen.items(), key=lambda x: str(x[0])):
        print(n, k, ex)


asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 20))
