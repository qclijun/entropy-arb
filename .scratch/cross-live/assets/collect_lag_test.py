#!/usr/bin/env python3
"""Delivery lag of entropy-collect's single-market sockets (SNDK legs), from exchange timestamps.

One socket per market, as entropy-collect opens them (lighter ids as of 2026-12-01: mainnet SNDK 11649, RH SNDK 4110). Lag = arrival - exchange time:
HL l2Book `data.time` (ms), Lighter `last_updated_at` (us). Run with entropy-collect's
proxy env (HTTPS_PROXY=127.0.0.1:7898, NO_PROXY=api.rh.lighter.xyz,...).
    .venv/bin/python .scratch/cross-live/assets/collect_lag_test.py [seconds]
"""
import asyncio
import json
import sys
import time

from websockets.asyncio.client import connect

HL = "wss://api.hyperliquid.xyz/ws"
LIGHTER = {"lighter": "wss://mainnet.zklighter.elliot.ai/stream?readonly=true",
           "lighter-rh": "wss://api.rh.lighter.xyz/stream?readonly=true"}


async def hl(coin, secs, out):
    async with connect(HL, open_timeout=15, max_size=2**23) as ws:
        await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "l2Book", "coin": coin, "fast": True}}))
        end = time.time() + secs
        while time.time() < end:
            msg = json.loads(await asyncio.wait_for(ws.recv(), 20))
            if msg.get("channel") == "l2Book":
                out.append(time.time() - msg["data"]["time"] / 1e3)


async def lighter(venue, market_id, secs, out):
    async with connect(LIGHTER[venue], open_timeout=15, max_size=2**23) as ws:
        end = time.time() + secs
        while time.time() < end:
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), max(1.0, end - time.time())))
            except asyncio.TimeoutError:
                break                       # a quiet market is not an error
            t = msg.get("type")
            if t == "connected":
                await ws.send(json.dumps({"type": "subscribe", "channel": f"order_book/{market_id}"}))
            elif t == "ping":
                await ws.send('{"type":"pong"}')
            elif t == "update/order_book":
                out.append(time.time() - msg["last_updated_at"] / 1e6)


async def run(label, coro, out):
    try:
        await coro
    except Exception as e:
        print(f"  {label}: socket error {type(e).__name__}: {e}", flush=True)


async def main(secs):
    legs = {"io:SNDK": [], "xyz:SNDK": [], "lighter SNDK": [], "lighter-rh SNDK": []}
    await asyncio.gather(run("io:SNDK", hl("io:SNDK", secs, legs["io:SNDK"]), None),
                         run("xyz:SNDK", hl("xyz:SNDK", secs, legs["xyz:SNDK"]), None),
                         run("lighter", lighter("lighter", 11649, secs, legs["lighter SNDK"]), None),
                         run("lighter-rh", lighter("lighter-rh", 4110, secs, legs["lighter-rh SNDK"]), None))
    print(f"{time.strftime('%F %H:%M:%S')} single-market sockets, {secs:g}s", flush=True)
    for name, v in legs.items():
        if not v:
            print(f"  {name:16s} no frames", flush=True)
            continue
        v.sort()
        q = lambda x: v[int(x * (len(v) - 1))] * 1e3  # noqa: E731
        print(f"  {name:16s} n={len(v):5d} lag ms p50={q(.5):6.0f} p90={q(.9):6.0f} p99={q(.99):6.0f} max={v[-1] * 1e3:6.0f}", flush=True)


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 300))
