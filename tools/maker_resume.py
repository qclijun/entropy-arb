"""Resume the Ondo LP maker after tools/maker_safe_stop.py.

Steps (each one checked; any failure aborts before the service is started):
  1. The service must be stopped (a running one is left alone).
  2. Restore quote.ahead_depth_min_usd: --depth, else the committed value
     (git HEAD), and validate the config. Failure restores the file.
  3. Latched L2 / L3 / HALT in the ledger: refuse, unless --ack-risk, which
     runs the runner's one-step acknowledgement (reconciles, places nothing).
  4. Read both venues' positions (reported; the service hedges any gap).
  5. Start the service, wait for startup_ok, then for the first Ondo order
     (the Lighter guard needs ~1 min of basis first), and count rate limits.

  .venv/bin/python tools/maker_resume.py [--depth 1000] [--ack-risk] [--enable-timer]
Exit codes: 0 quoting, 1 aborted, 3 started but no order within --quote-timeout.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from typing import Optional, Tuple

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from tools.maker_safe_stop import (DEPTH_LINE, PAUSED_DEPTH, Ledger, positions,  # noqa: E402
                                   say, sh, verdict, wait_startup)


def depth_of(text: str) -> float:
    hits = DEPTH_LINE.findall(text)
    if len(hits) != 1:
        raise ValueError(f"expected one ahead_depth_min_usd line, found {len(hits)}")
    return float(hits[0][1])


def resume_config_text(text: str, depth: float) -> Tuple[str, float]:
    """Return (text with the depth set, old value)."""
    if not 0 < depth < PAUSED_DEPTH:
        raise ValueError(f"depth {depth:g} is not a quoting value")
    old = depth_of(text)
    value = str(int(depth)) if float(depth).is_integer() else repr(depth)
    return DEPTH_LINE.sub(lambda m: f"{m.group(1)}{value}{m.group(3)}", text), old


def latched(led: Ledger) -> list:
    """Same rule as core.latched_risk, read-only: L2+ entries after the last ack."""
    out: list = []
    for _, kind, _, data in led._q(
            "select seq, kind, venue, data from events where kind in ('risk_ack', 'risk_level') order by seq"):
        e = json.loads(data)
        if kind == "risk_ack":
            out = []
        elif e.get("active") and e.get("level") in ("L2", "L3", "HALT"):
            out.append(e)
    return out


def committed_depth(config: str) -> Optional[float]:
    rel = os.path.relpath(os.path.abspath(config), os.path.abspath(ROOT))
    r = subprocess.run(["git", "-C", ROOT, "show", f"HEAD:{rel}"], capture_output=True, text=True)
    if r.returncode:
        return None
    d = depth_of(r.stdout)
    return d if d < PAUSED_DEPTH else None


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=os.path.join(ROOT, "live", "config-maker.yaml"))
    p.add_argument("--service", default="ondo-maker")
    p.add_argument("--depth", type=float, help="ahead_depth_min_usd to restore (default: git HEAD)")
    p.add_argument("--ack-risk", action="store_true", help="acknowledge a latched L2/L3/HALT first")
    p.add_argument("--enable-timer", action="store_true", help="also enable <service>.timer")
    p.add_argument("--quote-timeout", type=float, default=240, help="seconds to wait for the first order")
    p.add_argument("--dust-usd", type=float, default=10.0)
    args = p.parse_args()

    # 1. stopped?
    if sh("systemctl", "--user", "is-active", "--quiet", args.service).returncode == 0:
        raise SystemExit(f"ABORT: {args.service} is running; stop it first (tools/maker_safe_stop.py)")

    from entropy_arb.maker.config import load_maker_config

    # 2. restore depth
    depth = args.depth if args.depth is not None else committed_depth(args.config)
    if depth is None:
        raise SystemExit("ABORT: no committed quoting depth found; pass --depth")
    original = open(args.config).read()
    text, old = resume_config_text(original, depth)
    if text != original:
        with open(args.config, "w") as f:
            f.write(text)
    try:
        cfg = load_maker_config(args.config)[0]
    except Exception as exc:
        with open(args.config, "w") as f:
            f.write(original)
        raise SystemExit(f"ABORT: config invalid after restore, file restored: {exc}")
    say(f"ahead_depth_min_usd {old:g} -> {depth:g}")
    maker_market, hedge_market = cfg["maker"]["market"], cfg["hedge"]["market"]
    led_path = cfg["maker"]["ledger"]
    if not os.path.isabs(led_path):
        led_path = os.path.join(os.path.dirname(os.path.abspath(args.config)), led_path)
    led = Ledger(led_path)

    # 3. latched risk
    lat = latched(led)
    if lat:
        names = ", ".join(f"{e['level']} {e.get('trigger')}" for e in lat)
        if not args.ack_risk:
            raise SystemExit(f"ABORT: latched risk ({names}); look at it, then rerun with --ack-risk")
        say(f"acknowledging latched risk: {names}")
        r = subprocess.run([sys.executable, "-m", "entropy_arb.maker.runner", "--config", args.config,
                            "--ack-risk", "--max-steps", "1"], cwd=ROOT, capture_output=True,
                           text=True, timeout=180)
        if r.returncode or latched(led):
            raise SystemExit(f"ABORT: ack step failed (rc {r.returncode}): {r.stderr.strip()[-600:]}")
        say("risk acknowledged; one-step reconcile ok")

    # 4. positions
    o, h = positions(args, maker_market, hedge_market)
    px = led.last_fill_px() or 1.0
    state = verdict(o, h, px, args.dust_usd)
    say(f"ondo {o} lighter {h} net {o + h:+.6f} -> {state}"
        + ("  (the service will hedge the gap on start)" if state == "open" else ""))

    # 5. start and watch
    if args.enable_timer:
        sh("systemctl", "--user", "enable", "--now", f"{args.service}.timer")
        say(f"{args.service}.timer enabled")
    since = led.max_seq()
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    sh("systemctl", "--user", "reset-failed", args.service)
    r = sh("systemctl", "--user", "start", args.service)
    if r.returncode:
        raise SystemExit(f"ABORT: start failed: {r.stderr.strip()}")
    wait_startup(led, since, args.service, 90)
    say("started; startup reconcile ok; waiting for the first Ondo order (basis warm-up ~1 min)")
    end = time.time() + args.quote_timeout
    placed = None
    while time.time() < end:
        placed = next((s for s, k, v, d in led.kinds_after(since)
                       if k == "intent" and v != "lighter" and '"place"' in d), None)
        if placed or sh("systemctl", "--user", "is-active", "--quiet", args.service).returncode:
            break
        time.sleep(5)
    rl = sh("journalctl", "--user", "-u", args.service, "--since", started, "--no-pager", "-o", "cat")
    n_rl = rl.stdout.count("rate_limited")
    active = sh("systemctl", "--user", "is-active", args.service).stdout.strip()
    say(f"service {active}; rate_limited since start: {n_rl}")
    if active != "active":
        raise SystemExit(f"ABORT: service stopped after start; journalctl --user -u {args.service} -n 50")
    if not placed:
        say(f"WARNING: no Ondo order within {args.quote_timeout:g}s (book thin, guard, or position cap)")
        return 3
    say(f"quoting (first order seq {placed}). Stop with tools/maker_safe_stop.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
