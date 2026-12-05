"""Safely stop the Ondo LP maker: pause quoting, let open fills hedge, then stop.

Steps (each one checked; any failure aborts with the service left as it is):
  1. Pause: set quote.ahead_depth_min_usd to an unreachable value in the live
     config (comment kept) and validate the config. Already paused: skipped.
  2. Restart the service with the paused config. The old process cancels all
     Ondo orders on exit; the new one reconciles, places nothing, keeps hedging.
     A latched L2 makes the restart refuse: run the --ack-risk step by hand.
  3. Wait until Ondo + Lighter positions net to zero on two polls in a row.
     A residual below the Lighter minimum order is dust the hedger cannot
     send: reported, exit code 2.
  4. Stop the service, cancel all Ondo orders once more via REST, re-read
     positions.

The config stays paused, so a timer start will not quote either. To resume,
set ahead_depth_min_usd back to the printed value and restart.

  .venv/bin/python tools/maker_safe_stop.py [--disable-timer] [--timeout 180]
Exit codes: 0 flat and stopped, 2 stopped with dust, 1 aborted.
"""
import argparse
import asyncio
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Optional, Tuple

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

PAUSED_DEPTH = 1_000_000_000_000_000
DEPTH_LINE = re.compile(r"^(\s*ahead_depth_min_usd:\s*)([0-9.eE+]+)(.*)$", re.M)


def pause_config_text(text: str) -> Tuple[str, Optional[float]]:
    """Return (paused text, old value); old value None when already paused."""
    hits = DEPTH_LINE.findall(text)
    if len(hits) != 1:
        raise ValueError(f"expected one ahead_depth_min_usd line, found {len(hits)}")
    old = float(hits[0][1])
    if old >= PAUSED_DEPTH:
        return text, None
    return DEPTH_LINE.sub(lambda m: f"{m.group(1)}{PAUSED_DEPTH}{m.group(3)}", text), old


def verdict(ondo_pos: float, hedge_pos: float, px: float, dust_usd: float) -> str:
    """'flat', 'dust' (unhedgeable remainder) or 'open' (hedge still due)."""
    net = ondo_pos + hedge_pos
    if abs(net) < 1e-9:
        return "flat"
    return "dust" if abs(net) * px < dust_usd else "open"


def sh(*cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def say(msg: str) -> None:
    print(f"[{time.strftime('%T')}] {msg}", flush=True)


class Ledger:
    def __init__(self, path: str) -> None:
        self.path = path

    def _q(self, sql: str, args: tuple = ()) -> list:
        c = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def max_seq(self) -> int:
        return self._q("select coalesce(max(seq), 0) from events")[0][0]

    def kinds_after(self, seq: int) -> list:
        return self._q("select seq, kind, venue, data from events where seq > ? order by seq", (seq,))

    def last_fill_px(self) -> float:
        import json
        r = self._q("select data from events where kind = 'fill' order by seq desc limit 1")
        return float(json.loads(r[0][0])["px"]) if r else 0.0


async def read_positions(maker_market: str, hedge_market: str,
                         cancel: bool = False) -> Tuple[float, float]:
    import aiohttp
    from dotenv import load_dotenv
    from entropy_arb.maker.venue_lighter import LighterHedgeVenue
    from entropy_arb.maker.venue_ondo import OndoVenue
    load_dotenv(os.path.join(ROOT, ".env"))
    async with aiohttp.ClientSession() as s:
        ondo = OndoVenue.from_env(maker_market, s, sandbox=False)
        await ondo.load()
        if cancel:
            await ondo.cancel_all(maker_market)
        hedge = LighterHedgeVenue.from_env(s, hedge_market)
        await hedge.load()
        return await ondo.position(maker_market), await hedge.position(hedge_market)


def positions(args, maker_market: str, hedge_market: str, cancel: bool = False) -> Tuple[float, float]:
    for attempt in range(3):
        try:
            return asyncio.run(asyncio.wait_for(
                read_positions(maker_market, hedge_market, cancel), 60))
        except Exception as exc:  # network blips: retry, then give up loudly
            say(f"position read failed ({attempt + 1}/3): {exc!r}")
            time.sleep(3)
    raise SystemExit("ABORT: cannot read venue positions; service left as is")


def wait_startup(led: Ledger, since: int, service: str, timeout: float) -> None:
    end = time.time() + timeout
    while time.time() < end:
        kinds = [k for _, k, _, _ in led.kinds_after(since)]
        if "startup_ok" in kinds:
            return
        if sh("systemctl", "--user", "is-failed", "--quiet", service).returncode == 0:
            break
        time.sleep(2)
    raise SystemExit(
        f"ABORT: {service} did not reach startup_ok (latched risk or startup error).\n"
        f"  Check: journalctl --user -u {service} -n 50\n"
        "  A latched L2 needs the --ack-risk --max-steps 1 step by hand.")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=os.path.join(ROOT, "live", "config-maker.yaml"))
    p.add_argument("--service", default="ondo-maker")
    p.add_argument("--timeout", type=float, default=180, help="seconds to wait for a flat book")
    p.add_argument("--dust-usd", type=float, default=10.0, help="Lighter min order notional")
    p.add_argument("--disable-timer", action="store_true", help="also disable <service>.timer")
    args = p.parse_args()

    from entropy_arb.maker.config import load_maker_config
    cfg = load_maker_config(args.config)[0]
    maker_market, hedge_market = cfg["maker"]["market"], cfg["hedge"]["market"]
    led = Ledger(os.path.join(os.path.dirname(os.path.abspath(args.config)), cfg["maker"]["ledger"])
                 if not os.path.isabs(cfg["maker"]["ledger"]) else cfg["maker"]["ledger"])

    # 1. pause
    original = open(args.config).read()
    paused, old = pause_config_text(original)
    if old is None:
        say("config already paused")
    else:
        with open(args.config, "w") as f:
            f.write(paused)
        try:
            load_maker_config(args.config)
        except Exception as exc:
            with open(args.config, "w") as f:
                f.write(original)
            raise SystemExit(f"ABORT: paused config invalid, restored: {exc}")
        say(f"paused quoting (ahead_depth_min_usd {old:g} -> {PAUSED_DEPTH}); resume: set back to {old:g}")

    # 2. restart paused (or start, when stopped, so a pending hedge still runs)
    active = sh("systemctl", "--user", "is-active", "--quiet", args.service).returncode == 0
    o, h = positions(args, maker_market, hedge_market)
    px = led.last_fill_px() or 1.0
    state = verdict(o, h, px, args.dust_usd)
    say(f"service {'active' if active else 'inactive'}; ondo {o} lighter {h} -> {state}")
    if active or state == "open":
        since = led.max_seq()
        r = sh("systemctl", "--user", "restart", args.service)
        if r.returncode:
            raise SystemExit(f"ABORT: restart failed: {r.stderr.strip()}")
        wait_startup(led, since, args.service, 90)
        say("restarted paused; startup reconcile ok")

        # 3. wait for a flat book (two consecutive polls)
        t0, flat_polls = time.time(), 0
        end = t0 + args.timeout
        while True:
            o, h = positions(args, maker_market, hedge_market)
            state = verdict(o, h, px, args.dust_usd)
            flat_polls = flat_polls + 1 if state == "flat" else 0
            # dust: give the hedger 30 s in case a fill tops it up, then accept it
            if flat_polls >= 2 or (state == "dust" and time.time() - t0 > 30):
                break
            if time.time() > end:
                raise SystemExit(f"ABORT: still {state} after {args.timeout:g}s "
                                 f"(ondo {o} lighter {h}); service left running paused")
            time.sleep(3)
        placed = [s for s, k, v, d in led.kinds_after(since) if k == "intent" and v != "lighter"
                  and '"place"' in d]
        if placed:
            say(f"WARNING: {len(placed)} Ondo place intents after the paused restart (seq {placed[:5]})")

    # 4. stop, final cancel, final read
    r = sh("systemctl", "--user", "stop", args.service)
    if r.returncode:
        raise SystemExit(f"ABORT: stop failed: {r.stderr.strip()}")
    if args.disable_timer:
        sh("systemctl", "--user", "disable", "--now", f"{args.service}.timer")
        say(f"{args.service}.timer disabled")
    o, h = positions(args, maker_market, hedge_market, cancel=True)
    state = verdict(o, h, px, args.dust_usd)
    say(f"stopped; Ondo orders cancelled; ondo {o} lighter {h} net {o + h:+.6f} -> {state}")
    timer = sh("systemctl", "--user", "is-active", f"{args.service}.timer").stdout.strip()
    say(f"{args.service}.timer: {timer} (config stays paused, a timer start will not quote)")
    if state == "open":
        print("UNHEDGED: hedge by hand or start the service paused again", file=sys.stderr)
        return 1
    return 2 if state == "dust" else 0


if __name__ == "__main__":
    sys.exit(main())
