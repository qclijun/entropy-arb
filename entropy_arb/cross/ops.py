"""Operations around the xlive loop: alerts, stale books, the daily summary, `--status`.

Alerts tail the ledger rather than hooking the trader: whatever the trader or xlive
writes (halt, level, degraded open, closing alert, block, stale, refused, start, stop,
summary) becomes one Telegram message, and a failed send is only an `alert_failed`
event — the trading loop never waits on or sees it.
"""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, Optional

from entropy_arb.maker.ledger import Ledger

Send = Callable[[str], Awaitable[None]]


def alert_text(ev: dict) -> Optional[str]:
    """The message for one ledger event, or None if it is not worth one."""
    k, head = ev["kind"], f"xlive {ev.get('market')}"
    if k == "halt":
        return f"{head} HALT: {ev['reason']} (q1 {ev['pos']['q1']}, q2 {ev['pos']['q2']})"
    if k == "level":
        return f"{head} single-leg exposure: flattened {ev['done']} of {ev['excess']} on {ev['venue']}"
    if k == "open" and ev.get("degraded"):
        return (f"{head} degraded open: {ev['edge_filled_bps']:.1f}bp left after the first leg "
                f"(signal {ev['edge_bps']:.1f}bp, side {ev['side']:+d})")
    if k == "alert":
        return f"{head} still closing after {ev['closing_sec']:.0f}s (q1 {ev['q1']}, q2 {ev['q2']})"
    if k == "block":
        return f"{head} no new opens: {ev['why']}"
    if k == "stale":
        return f"{head} {ev['leg']}: no usable book (stale, thin or crossed) for {ev['sec']}s"
    if k == "refused":
        return f"{head} not started: {ev['reason']}"
    if k == "start":
        return f"{head} started ({ev['mode']}, entry {ev['entry_bps']}bp)"
    if k == "stop":
        return f"{head} stopped" + (f" holding q1 {ev['q1']}, q2 {ev['q2']}" if ev.get("q1") or ev.get("q2") else "")
    if k == "summary":
        return (f"{head} {ev['mode']} day to {time.strftime('%m-%d %H:%M', time.localtime(ev['ts']))}: "
                f"{ev['rounds']} rounds ${ev['usd']:+.2f}, {ev['opens']} opens ({ev['degraded']} degraded), "
                f"{ev['blocks']} blocks, {ev['halts']} halts, books valid {ev['valid']:.1%}")
    return None


class Alerts:
    """Sends `alert_text` for every ledger event after `since`."""

    def __init__(self, ledger: Ledger, send: Optional[Send], since: int) -> None:
        self.ledger, self.send, self.seq = ledger, send, since

    async def drain(self) -> None:
        for ev in self.ledger.events(since_seq=self.seq):
            self.seq = ev["seq"]
            text = alert_text(ev)
            if text and self.send:
                try:
                    await self.send(text)
                except Exception as e:           # an alert outage must never stop trading
                    self.ledger.append("alert_failed", ts=time.time(), market=ev.get("market"), error=str(e))

    async def run(self, stop: asyncio.Event, every: float = 2.0) -> None:
        while not stop.is_set():
            await self.drain()
            try:
                await asyncio.wait_for(stop.wait(), every)
            except asyncio.TimeoutError:
                pass


def summary_day(t: int) -> int:
    """The summary period `t` falls in: days starting 09:00 Asia/Shanghai (01:00 UTC)."""
    return (t - 3600) // 86400


class Stale:
    """A leg without a valid book for more than `limit` seconds: reported once per episode."""

    def __init__(self, t0: int, limit: int = 30) -> None:
        self.ok_at, self.limit, self.reported = t0, limit, False

    def seen(self, t: int, ok: bool) -> Optional[int]:
        if ok:
            self.ok_at, self.reported = t, False
            return None
        if t - self.ok_at > self.limit and not self.reported:
            self.reported = True
            return t - self.ok_at
        return None


def summary(ledger: Ledger, since: float, until: float, paper: bool) -> dict:
    """The day's activity for one mode, from the ledger's events in [since, until)."""
    ev = [e for e in ledger.events() if since <= e["ts"] < until and bool(e.get("paper")) == paper]
    of = lambda kind: [e for e in ev if e["kind"] == kind]   # noqa: E731
    ticks = of("tick")
    return {"rounds": len(of("round")), "usd": sum(e["usd"] for e in of("round")), "opens": len(of("open")),
            "degraded": sum(bool(e.get("degraded")) for e in of("open")), "blocks": len(of("block")),
            "halts": len(of("halt")),
            "valid": sum(e["valid"] for e in ticks) / max(1, sum(e["ticks"] for e in ticks))}


def status_text(ledger: Ledger, now: float) -> str:
    """`--status`: run state, position and today's (UTC) result, from the ledger alone."""
    starts, stops = ledger.events("start"), ledger.events("stop")
    if not starts:
        return "never started"
    start = starts[-1]
    ticks = [e for e in ledger.events("tick") if e["seq"] > start["seq"]]
    stopped = stops and stops[-1]["seq"] > start["seq"]
    alive = now - (ticks[-1]["ts"] if ticks else start["ts"]) < 120     # minute ticks keep coming
    state = "stopped" if stopped else "running" if alive else "not running (no stop recorded)"
    lines = [f"{start['mode']} {start['market']} {state} since "
             f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(start['ts']))}"
             + (f", last minute tick {now - ticks[-1]['ts']:.0f}s ago" if ticks else "")]
    pos = [e for e in ledger.events() if "pos" in e]
    if pos:
        e = pos[-1]
        lines.append(f"live position: side {e['state']['side']:+d}, q1 {e['pos']['q1']}, q2 {e['pos']['q2']}"
                     + (f", closing ({e['pos']['closing']['reason']})" if e['pos']['closing'] else ""))
    day = now // 86400 * 86400
    for paper in (True, False):
        s = summary(ledger, day, now + 1, paper)
        if s["opens"] or s["rounds"]:
            lines.append(f"today (UTC) {'paper' if paper else 'live'}: {s['rounds']} rounds ${s['usd']:+.2f}, "
                         f"{s['opens']} opens, {s['blocks']} blocks, {s['halts']} halts")
    return "\n".join(lines)
