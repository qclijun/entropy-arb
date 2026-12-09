"""Daily check of Hyperliquid HIP-3 growth mode for the F1 forward-strategy coins (maker-edge 14, P4c).

Growth mode cuts a HIP-3 market's all-in fees by >= 90% (Hyperliquid docs, trading/fees); io's
taker fee is ~0.86 bps with it and ~10x without, which is more than the strategy's 5-6 bps bands.
Compares `growthMode` with the previous run (logs/hl-growth-state.json) and sends Telegram on any
change; the first run only records the baseline.

    .venv/bin/python tools/hl_growth_check.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional

import aiohttp
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entropy_arb.cross.venues import HL_API  # noqa: E402
from entropy_arb.maker.alert import telegram_from_env  # noqa: E402

COINS = ["io:DRAM", "io:EWY", "io:NBIS", "io:PRL", "io:SNDK", "io:XIAOMI",
         "xyz:DRAM", "xyz:EWY", "xyz:NBIS", "xyz:SNDK"]
STATE = ROOT / "logs" / "hl-growth-state.json"


def changes(prev: Dict[str, Optional[str]], cur: Dict[str, Optional[str]]) -> List[str]:
    return [f"{c}: {prev.get(c)} -> {cur.get(c)}" for c in sorted(set(prev) | set(cur)) if prev.get(c) != cur.get(c)]


async def main() -> int:
    load_dotenv(ROOT / ".env")
    async with aiohttp.ClientSession() as session:
        cur: Dict[str, Optional[str]] = {}
        for dex in sorted({c.split(":")[0] for c in COINS}):
            async with session.post(HL_API, json={"type": "meta", "dex": dex},
                                    timeout=aiohttp.ClientTimeout(total=15)) as r:
                r.raise_for_status()
                listed = {a["name"]: a for a in (await r.json())["universe"]}
            for c in COINS:
                if c.startswith(dex + ":"):
                    a = listed.get(c)
                    cur[c] = "delisted" if a is None or a.get("isDelisted") else a.get("growthMode")
        print(" ".join(f"{c}={v}" for c, v in cur.items()))
        if STATE.exists():
            diff = changes(json.loads(STATE.read_text()), cur)
            if diff:
                msg = "HL growth mode changed (maker-edge H4 fee risk):\n" + "\n".join(diff)
                print(msg)
                send = telegram_from_env(session)
                if send is None:
                    print("telegram not configured", file=sys.stderr)
                    return 1
                await send(msg)
        STATE.write_text(json.dumps(cur, indent=1))
    return 0


assert changes({"io:A": "enabled"}, {"io:A": None}) == ["io:A: enabled -> None"]
assert changes({"io:A": "enabled"}, {"io:A": "enabled"}) == []

if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
