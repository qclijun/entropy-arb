"""Read-only probe of the live order adapters under the current proxy env (ticket 06).

Prints booleans only (no balances, keys or positions): REST load/position/equity on
lighter (mainnet ANT) and arcus (ANT-USD), and lighter's book + account websockets for
`--ws-sec` seconds. Places, cancels and arms nothing (arcus streams are not started:
they arm scheduleCancel).
"""
import argparse
import asyncio
import os
import sys
import time

import aiohttp
from dotenv import load_dotenv

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
from entropy_arb.maker.venue_arcus import ArcusVenue  # noqa: E402
from entropy_arb.maker.venue_lighter import LighterHedgeVenue  # noqa: E402


async def step(name, coro):
    t = time.monotonic()
    try:
        got = await coro
        print(f"  {name}: ok ({(time.monotonic() - t) * 1000:.0f}ms)")
        return got
    except Exception as e:  # report the type only: messages may echo account data
        print(f"  {name}: FAIL {type(e).__name__}")
        return None


async def main(ws_sec: float) -> None:
    load_dotenv()
    print(f"HTTPS_PROXY={'set' if os.getenv('HTTPS_PROXY') else 'unset'} NO_PROXY={os.getenv('NO_PROXY', '')}")
    async with aiohttp.ClientSession(trust_env=True) as session:
        print("lighter")
        lt = LighterHedgeVenue.from_env(session, "ANT")
        await step("load", lt.load())
        lt.init_signer()
        pos = await step("position", lt.position("ANT"))
        eq = await step("equity", lt.equity())
        print(f"  flat={pos == 0} free>=250={bool(eq and eq[1] >= 250)}")
        stop = asyncio.Event()
        tasks = lt.start_tasks(stop)
        await asyncio.sleep(ws_sec)
        book = lt.book(lt.base.market) if hasattr(lt.base, "market") else lt.base.book
        print(f"  book ws: bids={bool(getattr(book, 'bids', None))} asks={bool(getattr(book, 'asks', None))}")
        print(f"  account ws ready={lt.base.ready_to_trade()}")
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lt.close()
        print("arcus")
        ar = ArcusVenue.from_env("ANT-USD", session, testnet=False)
        await step("load", ar.load())
        pos = await step("position", ar.position("ANT-USD"))
        eq = await step("equity", ar.equity())
        print(f"  flat={pos == 0} free>=250={bool(eq and eq[1] >= 250)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--ws-sec", type=float, default=20)
    asyncio.run(main(ap.parse_args().ws_sec))
