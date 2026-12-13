"""Recount confirmed ONDO maker quotes, FIFO hedge costs and mid offsets (read-only)."""
from __future__ import annotations

import argparse
import asyncio
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
import csv
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
from typing import Any

from entropy_arb.maker.venue_ondo import OndoVenue

Event = dict[str, Any]
Tick = tuple[float, float | None]
Quote = tuple[float, float, str, float]
BINS = (0, 1, 2, 3, 4, 5, 10, 25)
LABELS = ("<0", "0–1", "1–2", "2–3", "3–4", "4–5", "5–10", "10–25", "≥25")
EPS = 1e-8


def epoch(value: str) -> float:
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("timestamp requires an explicit timezone")
    return timestamp.timestamp()


def sign(event: Event) -> int:
    return 1 if event["side"] == "buy" else -1


def band(value: float) -> str:
    return LABELS[bisect_right(BINS, round(value, 9))]


def ledger_snapshot(path: Path, market: str, hedge_market: str, end: float,
                    max_seq: int | None) -> tuple[list[Event], int, str]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.execute("BEGIN")
        head = db.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
        if max_seq is not None and not 0 <= max_seq <= head:
            raise ValueError(f"ledger max seq must be between 0 and {head}")
        if max_seq is None:
            # Freeze the last recorded event before the cutoff. Late-arriving fills
            # can be included by passing a later explicit snapshot sequence.
            max_seq = db.execute(
                "SELECT coalesce(max(seq), 0) FROM events WHERE ts < ?", (end,)
            ).fetchone()[0]
        selected = db.execute("""
            SELECT seq, ts, kind, market, venue, coid, fill_id, data FROM events
            WHERE seq<=? AND ts<? AND (
                (venue='ondo' AND market=?) OR (venue='lighter' AND market=?) OR
                (venue IS NULL AND (market IS NULL OR market=?) AND
                    kind IN ('loss_anchor','run','risk_level'))
            ) ORDER BY seq
        """, (max_seq, end, market, hedge_market, market))
        digest = hashlib.sha256()
        events = []
        for row in selected:
            digest.update(repr(row).encode() + b"\n")
            seq, ts, kind, symbol, venue, coid, fill_id, data = row
            events.append(dict(json.loads(data), seq=seq, ts=ts, kind=kind, market=symbol,
                               venue=venue, coid=coid, fill_id=fill_id))
        return events, max_seq, digest.hexdigest()
    finally:
        db.close()


def quote_intervals(events: list[Event], start: float, end: float
                    ) -> tuple[list[Quote], Counter[str]]:
    chains: dict[str, list[Event]] = defaultdict(list)
    barriers = []
    for event in events:
        if event["venue"] != "ondo":
            continue
        if event["kind"] == "cancel_all":
            barriers.append(event)
        elif event["coid"]:
            chains[event["coid"]].append(event)
    barrier_seqs = [event["seq"] for event in barriers]
    intervals = []
    counts: Counter[str] = Counter()
    for chain in chains.values():
        place = next((e for e in chain if e["kind"] == "intent" and
                      e["action"] == "place" and not e.get("ioc")), None)
        ack = next((e for e in chain if e["kind"] == "place_result" and
                    e["result"] == "accepted"), None)
        if place is None or ack is None:
            continue
        candidates = [(end, "cutoff")]
        candidates.extend((e["ts"], e["kind"]) for e in chain if e["seq"] > ack["seq"] and
                          (e["kind"] == "order_final" or e["kind"] == "cancel_ack" and e["ack"]))
        index = bisect_right(barrier_seqs, ack["seq"])
        if index < len(barriers):
            barrier = barriers[index]
            ack_ts = barrier.get("ack_ts")
            if ack_ts is None:
                candidates.append((barrier["ts"], "cancel_all_legacy_estimate"))
            else:
                candidates.append((ack_ts, "cancel_all_ack"))
        cumulative = 0.0
        for fill in sorted((e for e in chain if e["kind"] == "fill"), key=lambda e: e["ts"]):
            cumulative += fill["qty"]
            if cumulative >= place["qty"] - EPS:
                candidates.append((fill["ts"], "full_fill"))
                break
        finish, reason = min(candidates)
        if finish < start or finish == start and ack["ts"] < start:
            continue
        begin = max(start, ack["ts"])
        if finish <= begin:
            counts["no_confirmed_lifetime"] += 1
            continue
        counts[reason] += 1
        intervals.append((begin, finish, place["side"], place["px"]))
    return sorted(intervals), counts


def coverage(quotes: list[Quote], start: float, end: float
             ) -> tuple[dict[str, float], list[tuple[float, float, float]]]:
    endpoints: dict[float, Counter[str]] = defaultdict(Counter)
    for begin, finish, side, _ in quotes:
        if begin < end and finish > start:
            endpoints[max(begin, start)][side] += 1
            endpoints[min(finish, end)][side] -= 1
    endpoints[end]
    state: Counter[str] = Counter()
    total = dict.fromkeys(("off", "buy", "sell", "buy+sell"), 0.0)
    gaps = []
    last = start
    for now in sorted(endpoints):
        present = "+".join(side for side in ("buy", "sell") if state[side] > 0) or "off"
        total[present] += now - last
        if present == "off" and now > last:
            gaps.append((now - last, last, now))
        state.update(endpoints[now])
        last = now
    total["any"] = total["buy"] + total["sell"] + total["buy+sell"]
    total["buy_total"] = total["buy"] + total["buy+sell"]
    total["sell_total"] = total["sell"] + total["buy+sell"]
    return total, sorted(gaps, reverse=True)


def day_dirs(root: Path, start: float, end: float):
    day = datetime.fromtimestamp(start, UTC).date()
    last = datetime.fromtimestamp(end, UTC).date()
    while day <= last:
        yield root / day.isoformat()
        day += timedelta(days=1)


def ondo_market(root: Path, market: str, start: float, end: float, stale: float
                ) -> tuple[list[Tick], dict[str, tuple[float, float]], dict[str, Any]]:
    ticks: list[Tick] = []
    trades = {}
    sources: dict[str, Any] = {}
    for directory in day_dirs(root, start - stale, end):
        path = directory / "ondo.raw.tsv.gz"
        if not path.exists():
            sources[directory.name] = {"status": "missing"}
            continue
        last = None
        status = "read"
        try:
            with gzip.open(path, "rt") as stream:
                for line in stream:
                    if not line.endswith("\n"):
                        status = "incomplete_tail"
                        break
                    recv, _, payload = line.split("\t", 2)
                    received = int(recv) / 1000
                    if received >= end:
                        last = end
                        break
                    if received < start - stale:
                        continue
                    last = received
                    if "depthBooksPerps" not in payload and "tradesPerps" not in payload:
                        continue
                    message = json.loads(payload)
                    if message.get("type") != "update":
                        continue
                    for row in message.get("data") or []:
                        if row.get("market") != market:
                            continue
                        if message["channel"] == "depthBooksPerps":
                            bid = max((float(x[0]) for x in row.get("bids") or []), default=0)
                            ask = min((float(x[0]) for x in row.get("asks") or []), default=0)
                            ticks.append((received, (bid + ask) / 2 if 0 < bid <= ask else None))
                        elif message["channel"] == "tradesPerps" and row.get("id"):
                            ts = epoch(row["time"])
                            if start <= ts < end:
                                trades[row["id"]] = (ts, float(row["cost"]))
        except EOFError:
            # The recorder can leave the last gzip member open during a live read.
            status = "incomplete_tail"
        sources[directory.name] = {"status": status, "through": last}
    return sorted(ticks, key=lambda t: t[0]), trades, sources


def offset_distribution(quotes: list[Quote], ticks: list[Tick], end: float, stale: float
                        ) -> tuple[dict[str, defaultdict[str, float]], list[float], list[Quote]]:
    times = [t for t, _ in ticks]
    by_side: dict[str, defaultdict[str, float]] = {
        "buy": defaultdict(float), "sell": defaultdict(float),
    }
    weighted = []
    eligible = []
    for begin, finish, side, price in quotes:
        index = max(0, bisect_right(times, begin) - 1)
        known = 0.0
        while index < len(ticks) and times[index] < finish:
            ts, mid = ticks[index]
            next_ts = times[index + 1] if index + 1 < len(times) else end
            a, b = max(begin, ts), min(finish, next_ts, ts + stale)
            if mid and b > a:
                distance = (mid - price if side == "buy" else price - mid) / mid * 1e4
                duration = b - a
                by_side[side][band(distance)] += duration
                known += duration
                weighted.append((distance, duration))
                if 0 <= distance < 5:
                    eligible.append((a, b, side, price))
            index += 1
        by_side[side]["unknown"] += max(0, finish - begin - known)
    targets = deque(sum(t for _, t in weighted) * q for q in (0.1, 0.5, 0.9))
    quantiles = []
    cumulative = 0.0
    for distance, duration in sorted(weighted):
        cumulative += duration
        while targets and cumulative >= targets[0]:
            targets.popleft()
            quantiles.append(distance)
    return by_side, quantiles, eligible


def lighter_book(root: Path, market: str, start: float, end: float, stale: float
                 ) -> tuple[list[float], list[float]]:
    books = []
    for directory in day_dirs(root, start - stale, end):
        path = directory / f"lighter.{market}.csv"
        if not path.exists():
            continue
        with path.open() as stream:
            for row in csv.DictReader(stream):
                if not row["recv_ms"] or not row["srv_ms"] or not row["bid"] or not row["ask"]:
                    continue
                received = int(row["recv_ms"]) / 1000
                if received >= end:
                    break
                if received >= start - stale:
                    bid, ask = float(row["bid"]), float(row["ask"])
                    if 0 < bid <= ask:
                        books.append((int(row["srv_ms"]) / 1000, (bid + ask) / 2))
    books.sort(key=lambda row: row[0])
    return [b[0] for b in books], [b[1] for b in books]


def match_fills(fills: list[Event], pushes: dict[str, Event], intents: dict[str, Event],
                start: float, book: tuple[list[float], list[float]], stale: float
                ) -> tuple[list[Event], list[Event]]:
    lots: deque[tuple[Event, float]] = deque()
    matches = []
    times, mids = book
    for hedge in fills:
        left = hedge["qty"]
        while left > EPS and lots and sign(lots[0][0]) != sign(hedge):
            first, remaining = lots.popleft()
            qty = min(left, remaining)
            if hedge["ts"] >= start:
                direction = sign(first)
                pair = {
                    "from": first["venue"], "to": hedge["venue"], "side": first["side"],
                    "first_ts": first["ts"], "second_ts": hedge["ts"], "qty": qty,
                    "basis_usd": qty * first["px"],
                    "price_cost_usd": direction * (first["px"] - hedge["px"]) * qty,
                    "fees_usd": qty * (first["fee"]/first["qty"] + hedge["fee"]/hedge["qty"]),
                }
                push_mid = pushes.get(first["fill_id"], {}).get("hedge_mid")
                intent_mid = intents.get(hedge["coid"], {}).get("mid")
                index = bisect_left(times, hedge["ts"]) - 1
                if (first["venue"], hedge["venue"]) == ("ondo", "lighter") and push_mid and intent_mid:
                    if index >= 0 and hedge["ts"] - times[index] <= stale:
                        prices = (first["px"], push_mid, intent_mid, mids[index], hedge["px"])
                        pair["parts_usd"] = [direction * qty * (a - b) for a, b in zip(prices, prices[1:])]
                matches.append(pair)
            if remaining - qty > EPS:
                lots.appendleft((first, remaining - qty))
            left -= qty
        if left > EPS:
            lots.append((hedge, left))
    return matches, [{"venue": e["venue"], "side": e["side"], "ts": e["ts"], "qty": left}
                     for e, left in lots]


def activity(fills: list[Event]) -> Event:
    return {"count": len(fills), "qty": sum(e["qty"] for e in fills),
            "notional_usd": sum(e["qty"] * e["px"] for e in fills),
            "fees_usd": sum(e["fee"] for e in fills),
            "net_qty": sum(sign(e) * e["qty"] for e in fills)}


def pair_totals(pairs: list[Event]) -> Event:
    notional = sum(p["basis_usd"] for p in pairs)
    price = sum(p["price_cost_usd"] for p in pairs)
    fees = sum(p["fees_usd"] for p in pairs)
    return {"count": len(pairs), "qty": sum(p["qty"] for p in pairs), "basis_usd": notional,
            "price_cost_usd": price, "fees_usd": fees, "total_cost_usd": price + fees,
            "total_cost_bps": (price + fees) / notional * 1e4 if notional else None}


async def fetch_ondo_funding(market: str, start: float, end: float, env_file: Path) -> Event:
    import aiohttp
    from dotenv import load_dotenv

    load_dotenv(env_file)
    cursor = None
    seen = set()
    rows: list[Event] = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        rest = OndoVenue.from_env(market, session, sandbox=False).rest
        while True:
            page = await rest.funding_fees(market, math.floor(start * 1000), math.ceil(end * 1000),
                                          cursor=cursor)
            rows.extend({"market": row["market"], "time": row["time"], "amount": row["amount"]}
                        for row in page["result"]
                        if row["market"] == market and start <= epoch(row["time"]) < end)
            cursor = page.get("pageInfo", {}).get("nextCursor")
            if not cursor:
                break
            if cursor in seen:
                raise RuntimeError("Ondo funding cursor repeated")
            seen.add(cursor)
    return {"market": market, "start": start, "end": end, "rows": rows}


def funding(api: Event, market: str, start: float, end: float, fills: list[Event],
            ticks: list[Tick], stale: float) -> Event:
    verified = api.get("ondo_funding")
    rows: list[Event]
    if (verified is not None and verified["market"] == market and
            verified["start"] <= start and verified["end"] >= end):
        rows = [r for r in verified["rows"] if start <= epoch(r["time"]) < end]
        received = sum((Decimal(r["amount"]) for r in rows), Decimal(0))
        ondo: Event = {"status": "settled", "received_usd": float(received), "rows": rows}
    else:
        times = [t for t, _ in ticks]
        rows = []
        for rate in api.get("ondo_public_funding_rates", []):
            ts = epoch(rate["time"])
            if rate["market"] != market or not start <= ts < end:
                continue
            qty = sum(sign(e) * e["qty"] for e in fills if e["ts"] < ts)
            if abs(qty) <= EPS:
                continue
            index = bisect_right(times, ts) - 1
            mid = ticks[index][1] if index >= 0 and ts - times[index] <= stale else None
            amount = -qty * mid * float(rate["fundingRate"]) if mid else None
            rows.append({"time": rate["time"], "received_usd": amount})
        observed = [r["received_usd"] for r in rows if r["received_usd"] is not None]
        ondo = {"status": "estimated" if observed else "unknown",
                "received_usd": sum(observed) if observed else None, "rows": rows,
                "missing_mid": len(rows) - len(observed)}
    li = api.get("lighter", {})
    rows = []
    for row in li.get("funding", []):
        ts = float(row["timestamp"])
        if ts > 10**12:
            ts /= 1000
        if start <= ts < end:
            rows.append(row)
    # The captured input can have a narrower time range than the report.
    lighter = {"status": "observed_settlements" if "funding" in li else "unknown",
               "observed_through": li.get("captured"),
               "received_usd": float(sum((Decimal(str(r["change"])) for r in rows), Decimal(0)))
               if "funding" in li else None, "rows": rows}
    return {"ondo": ondo, "lighter": lighter}


def build_report(args: argparse.Namespace, api: Event) -> Event:
    start, end = args.start, args.end
    events, seq, digest = ledger_snapshot(args.ledger, args.market, args.hedge_market, end,
                                          args.ledger_max_seq)
    anchors = [e["ts"] for e in events if e["kind"] == "loss_anchor" and e.get("period") == "weekly"]
    active_start = args.active_start
    if active_start is None:
        active_start = min((t for t in anchors if t >= start), default=start)
    quotes, terminal = quote_intervals(events, start, end)
    ticks, public, sources = ondo_market(args.ticks, args.market, start, end, args.stale)
    for path in args.trades_csv:
        with path.open() as stream:
            for row in csv.DictReader(stream):
                ts = float(row["ts"])
                if start <= ts < end and row.get("id"):
                    public[row["id"]] = (ts, float(row["notional"]))
    by_side, quantiles, eligible = offset_distribution(quotes, ticks, end, args.stale)
    offset_seconds = {label: sum(side.get(label, 0.0) for side in by_side.values())
                      for label in (*LABELS, "unknown") if any(label in side for side in by_side.values())}
    fills = sorted((e for e in events if e["kind"] == "fill"), key=lambda e: (e["ts"], e["seq"]))
    pushes = {e["push_fill_id"]: e for e in events if e["kind"] == "fill_push"
              and e["venue"] == "ondo"}
    intents = {e["coid"]: e for e in events if e["kind"] == "intent" and e["venue"] == "lighter"
               and e.get("action") == "place"}
    book = lighter_book(args.ticks, args.hedge_market, start, end, args.stale)
    pairs, unmatched = match_fills(fills, pushes, intents, start, book, args.stale)
    cross = [p for p in pairs if (p["from"], p["to"]) == ("ondo", "lighter")]
    in_window = [e for e in fills if start <= e["ts"] < end]
    runtime = [e for e in events if e["ts"] >= start and
               e["kind"] in ("run", "risk_level", "startup_ok", "cancel_all")]
    fill_offset_bins: Counter[str] = Counter()
    for fill in in_window:
        mid = pushes.get(fill["fill_id"], {}).get("ondo_mid") if fill["venue"] == "ondo" else None
        if mid:
            fill_offset_bins[band(sign(fill) * (mid - fill["px"]) / mid * 1e4)] += 1
    active, gaps = coverage(quotes, active_start, end)
    return {
        "start": start, "end": end, "active_start": active_start,
        "market": args.market, "hedge_market": args.hedge_market,
        "ledger_max_seq": seq, "ledger_sha256": digest, "tick_sources": sources,
        "runtime_events": runtime, "active_quotes_at_cutoff": [q for q in quotes if q[1] == end],
        "last_fill_ts": {v: max((e["ts"] for e in in_window if e["venue"] == v), default=None)
                         for v in ("ondo", "lighter")},
        "volume": {v: {side: activity([e for e in in_window if e["venue"] == v and
                          (side == "total" or side == e["side"])])
                       for side in ("total", "buy", "sell")} for v in ("ondo", "lighter")},
        "public_volume": {label: {"count": sum(ts >= begin for ts, _ in public.values()),
                                   "notional_usd": sum(n for ts, n in public.values() if ts >= begin)}
                          for label, begin in (("calendar", start), ("active", active_start))},
        "coverage_seconds": coverage(quotes, start, end)[0], "active_coverage_seconds": active,
        "active_band_0_5_seconds": coverage(eligible, active_start, end)[0],
        "longest_active_gaps": gaps[:10], "quote_terminal_counts": terminal,
        "quote_offset_seconds": offset_seconds,
        "quote_offset_seconds_by_side": by_side, "quote_offset_p10_p50_p90_bps": quantiles,
        "fill_offset_counts": fill_offset_bins,
        "hedge_cost": pair_totals(cross),
        "hedge_cost_by_ondo_side": {side: pair_totals([p for p in cross if p["side"] == side])
                                   for side in ("buy", "sell")},
        "all_matched_cost": pair_totals(pairs), "fifo_pairs": pairs, "unmatched": unmatched,
        "funding": funding(api, args.market, start, end,
                           [e for e in fills if e["venue"] == "ondo"], ticks, args.stale),
    }


def write_private(path: Path, content: str, mode: str) -> None:
    with open(path, mode, encoding="utf-8",
              opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        stream.write(content)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, type=epoch)
    parser.add_argument("--end", required=True, type=epoch)
    parser.add_argument("--active-start", type=epoch)
    parser.add_argument("--market", default="SNDK-USD.P")
    parser.add_argument("--hedge-market", help="default: Ondo market base symbol")
    parser.add_argument("--ledger", type=Path, default=Path("live/logs/maker-live.db"))
    parser.add_argument("--ledger-max-seq", type=int)
    parser.add_argument("--ticks", type=Path, default=Path("logs/ticks"))
    parser.add_argument("--trades-csv", type=Path, action="append", default=[])
    parser.add_argument("--stale", type=float, default=5, help="maximum mid age in seconds")
    parser.add_argument("--api-input", type=Path)
    parser.add_argument("--fetch-ondo-funding", action="store_true", help="authenticated GET only")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--save-api-input", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.start >= args.end or (args.active_start is not None and
                                  not args.start <= args.active_start < args.end):
        parser.error("expected start <= active-start < end and start < end")
    if not math.isfinite(args.stale) or args.stale <= 0:
        parser.error("--stale must be positive and finite")
    args.hedge_market = args.hedge_market or args.market.split("-", 1)[0]
    api = json.loads(args.api_input.read_text()) if args.api_input else {}
    if args.fetch_ondo_funding:
        api["ondo_funding"] = asyncio.run(fetch_ondo_funding(
            args.market, args.start, args.end, args.env_file))
    if args.save_api_input:
        write_private(args.save_api_input, json.dumps(api, ensure_ascii=False, indent=2) + "\n", "x")
    result = json.dumps(build_report(args, api), ensure_ascii=False, indent=2) + "\n"
    if args.output:
        write_private(args.output, result, "w")
    else:
        print(result, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
