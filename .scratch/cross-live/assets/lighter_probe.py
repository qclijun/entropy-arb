#!/usr/bin/env python3
"""Lighter mainnet ANT taker probe: N x ($USD buy IOC, then sell IOC back), timing each leg.

Measures send->place() return (we know the fill) and send->exchange trade timestamp,
plus fill ratio within a CAP_BPS price cap. Real money: user approved $20 x 10 on 2026-12-01.
    .venv/bin/python .scratch/cross-live/assets/lighter_probe.py --rounds 10 --usd 20 --confirm-live
"""
import argparse, asyncio, json, math, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv  # noqa: E402
import aiohttp  # noqa: E402
from entropy_arb.maker.venue import OrderRequest  # noqa: E402
from entropy_arb.maker.venue_lighter import LighterHedgeVenue  # noqa: E402


async def main(a) -> None:
    load_dotenv(ROOT / ".env")
    rows = []
    async with aiohttp.ClientSession() as session:
        v = LighterHedgeVenue.from_env(session, "ANT")
        await v.load()
        v.init_signer()
        stop = asyncio.Event()
        tasks = list(v.start_tasks(stop))
        try:
            for _ in range(60):
                if v.book("ANT").mid() is not None and v.disconnected_at() is None:
                    break
                await asyncio.sleep(0.5)
            else:
                sys.exit("no fresh ANT book")
            meta = v.meta("ANT")
            _, cursor = await v.fetch_fills("ANT", None)
            pos0 = await v.position("ANT")
            print(f"start position {pos0:g}, qty_step {meta.qty_step:g}", flush=True)
            for i in range(a.rounds):
                for side in ("buy", "sell"):
                    b = v.book("ANT")
                    best = b.best_ask() if side == "buy" else b.best_bid()
                    best_px = best[0] if isinstance(best, tuple) else best
                    px = meta.round_px(best_px * (1 + (a.cap if side == "buy" else -a.cap) / 1e4),
                                       up=side == "buy")
                    qty = math.ceil(a.usd / best_px / meta.qty_step) * meta.qty_step
                    if side == "sell":
                        qty = held
                    coid = f"probe{int(time.time())}-{i}-{side}"
                    t0 = time.time()
                    res = await v.place(OrderRequest(coid, "ANT", side, px, round(qty, 8),
                                                     post_only=False, reduce_only=side == "sell"))
                    t1 = time.time()
                    st = await v.query_order(coid)
                    filled = st.filled_qty if st else 0.0
                    if side == "buy":
                        held = filled
                    rows.append(dict(i=i, side=side, coid=coid, t0=t0, ret_ms=round((t1 - t0) * 1e3),
                                     res=res, state=st.state if st else None, qty=qty, filled=filled,
                                     best=best_px, cap_px=px))
                    print(json.dumps(rows[-1]), flush=True)
                    if side == "buy" and filled <= 0:
                        break  # nothing to sell back
                    await asyncio.sleep(a.gap)
            await asyncio.sleep(5)  # trades list lags the order end by a few seconds
            fills, _ = await v.fetch_fills("ANT", cursor)
            by = {}
            for f in fills:
                by.setdefault(f.coid, []).append(f)
            for r in rows:
                fs = by.get(r["coid"], [])
                if fs:
                    q = sum(f.qty for f in fs)
                    r["avg_px"] = sum(f.px * f.qty for f in fs) / q
                    r["fill_ms"] = round((min(f.ts for f in fs) - r["t0"]) * 1e3)
                    r["fee"] = sum(f.fee for f in fs)
                    r["slip_bps"] = round(1e4 * (r["avg_px"] / r["best"] - 1) * (1 if r["side"] == "buy" else -1), 2)
            pos1 = await v.position("ANT")
            print(f"end position {pos1:g} (start {pos0:g})", flush=True)
            out = Path(__file__).with_name(f"lighter_probe_{int(time.time())}.json")
            out.write_text(json.dumps(rows, indent=1))
            print("wrote", out)
        finally:
            stop.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await v.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--usd", type=float, default=20.0)
    ap.add_argument("--cap", type=float, default=5.0, help="IOC price cap vs best, bps")
    ap.add_argument("--gap", type=float, default=3.0, help="seconds between orders")
    ap.add_argument("--confirm-live", action="store_true")
    a = ap.parse_args()
    if not a.confirm_live or a.usd > 25:
        sys.exit("real money: pass --confirm-live, --usd <= 25")
    asyncio.run(main(a))
