#!/usr/bin/env python3
"""Pick the xcollect allowlist: non-crypto ranked by replayed edge, plus top crypto by market cap.

Reads an xbacktest CSV run over a full-universe recording, so every pair has
been replayed. A symbol listed on Hyperliquid's main dex counts as crypto (that
dex lists nothing else); everything else is non-crypto.

  non-crypto  pair's thinner leg trades >= --min-volume USD/24h (live from each
              venue now), best pair per symbol by $/day at the better entry
              threshold, kept if $/day > 0 and rounds >= --min-rounds.
  crypto      CoinGecko top --crypto by market cap, stablecoins (~$1) and the
              RWA tokens in NOT_CRYPTO dropped, kept if pairable in the CSV.

    .venv/bin/python tools/xbacktest.py --days 2026-11-18,2026-11-19,2026-11-20 --csv /tmp/full.csv
    HTTPS_PROXY=http://127.0.0.1:7898 NO_PROXY=api.rh.lighter.xyz,api.coingecko.com \
        .venv/bin/python tools/xsymbols.py /tmp/full.csv > /tmp/symbols.txt   # ranking goes to stderr

Proxies come from HTTPS_PROXY / NO_PROXY: venues as in entropy-xcollect.service;
CoinGecko is refused on the direct port (2026-11-27), so it bypasses it too.
Public endpoints only.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entropy_arb.config import LIGHTER_PROFILES  # noqa: E402
from entropy_arb.cross.venues import ARCUS_API, HL_API  # noqa: E402

COINGECKO = "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&order=market_cap_desc&per_page=60"
NOT_CRYPTO = {"XAUT", "PAXG", "FIGR_HELOC"}  # tokenised gold / loans: not what "top crypto" means


def get(url: str, body: dict | None = None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def fetch_volumes() -> dict[str, float]:
    """'<venue>.<venue ticker>' -> 24h USD volume, keyed like xbacktest's a/b columns."""
    out: dict[str, float] = {}
    for dex in [""] + [d["name"] for d in get(HL_API, {"type": "perpDexs"}) if d]:
        meta, ctx = get(HL_API, {"type": "metaAndAssetCtxs", "dex": dex})
        for a, c in zip(meta["universe"], ctx):
            out[f"{'hl-' + dex if dex else 'hl'}.{a['name'].split(':')[-1]}"] = float(c.get("dayNtlVlm") or 0)
    for venue, prof in LIGHTER_PROFILES.items():
        for x in get(prof.api_url + "/api/v1/orderBookDetails")["order_book_details"]:
            out[f"{venue}.{x['symbol']}"] = float(x.get("daily_quote_token_volume") or 0)
    for x in get(ARCUS_API + "/markets")["markets"]:
        out[f"arcus.{x['baseAsset']}"] = float(x.get("volume24hNotional") or 0)
    return out


def crypto_symbols(rows: list[dict]) -> set[str]:
    return {r["symbol"] for r in rows if "hl" in (r["a"].split(".")[0], r["b"].split(".")[0])}


def rank_noncrypto(rows: list[dict], volumes: dict[str, float],
                   min_volume: float, min_rounds: int) -> list[tuple[str, dict]]:
    """[(symbol, best pair row + day/rounds/minvol)], best $/day first."""
    crypto = crypto_symbols(rows)
    best: dict[str, dict] = {}
    for r in rows:
        if r["symbol"] in crypto:
            continue
        minvol = min(volumes.get(r["a"], 0.0), volumes.get(r["b"], 0.0))
        if minvol < min_volume:
            continue
        t = max(("15", "25"), key=lambda e: float(r[f"usd_day@{e}"] or 0))
        x = dict(r, day=float(r[f"usd_day@{t}"] or 0), rounds=int(float(r[f"rounds@{t}"] or 0)), minvol=minvol)
        if x["day"] > 0 and x["rounds"] >= min_rounds and x["day"] > best.get(r["symbol"], {"day": 0})["day"]:
            best[r["symbol"]] = x
    return sorted(best.items(), key=lambda kv: -kv[1]["day"])


def top_crypto(coins: list[dict], pairable: set[str], n: int) -> tuple[list[str], list[str]]:
    """(kept, top-n coins with no cross-venue pair), market-cap order."""
    ranked = [c["symbol"].upper() for c in coins
              if c["symbol"].upper() not in NOT_CRYPTO and abs((c.get("current_price") or 0) - 1) > 0.03][:n]
    return [s for s in ranked if s in pairable], [s for s in ranked if s not in pairable]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("csv", type=Path, help="xbacktest --csv output over a full-universe recording")
    ap.add_argument("--min-volume", type=float, default=500_000, help="thinner leg, USD per 24h")
    ap.add_argument("--min-rounds", type=int, default=3)
    ap.add_argument("--crypto", type=int, default=20, help="top N coins by market cap")
    args = ap.parse_args()

    rows = list(csv.DictReader(args.csv.open()))
    ranked = rank_noncrypto(rows, fetch_volumes(), args.min_volume, args.min_rounds)
    kept, unpaired = top_crypto(get(COINGECKO), crypto_symbols(rows), args.crypto)

    for i, (s, x) in enumerate(ranked, 1):
        print(f"{i:2d} {s:<10} {x['a']:<18} {x['b']:<20} thin leg ${x['minvol'] / 1e6:6.2f}M "
              f"$/day {x['day']:6.1f} rounds {x['rounds']:3d}", file=sys.stderr)
    print(f"crypto top {args.crypto} without a cross-venue pair: {' '.join(unpaired) or '-'}", file=sys.stderr)
    print(f"# 非加密（{len(ranked)}）")
    print("\n".join(s for s, _ in ranked))
    print(f"# 加密（{len(kept)}）")
    print("\n".join(kept))


if __name__ == "__main__":
    main()
