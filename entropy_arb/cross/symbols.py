"""Which listings on different venues are the same contract.

A market is identified by `<venue>.<base>` using the venue's own ticker, and
that is what gets recorded. The canonical symbol joining venues is derived
here at read time, so correcting an alias re-pairs data already on disk.
"""
from __future__ import annotations

import itertools
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

ALIASES_PATH = Path(__file__).resolve().parents[2] / "record" / "aliases.yaml"
_KILO = re.compile(r"k([A-Z0-9]+)")


@dataclass(frozen=True)
class Market:
    venue: str                        # hl, hl-io, hl-xyz, lighter, lighter-rh, arcus
    base: str                         # the venue's ticker, dex prefix stripped
    native: str                       # what its API subscribes by: coin / market id / ticker
    fee_bps: Optional[float] = None   # base-tier taker fee, when the venue publishes one

    @property
    def id(self) -> str:
        return f"{self.venue}.{self.base}"


def load_aliases(path: Path = ALIASES_PATH) -> dict[str, str]:
    return (yaml.safe_load(Path(path).read_text()) or {}).get("aliases") or {}


def canon(venue: str, base: str, aliases: dict[str, str]) -> str:
    """Canonical symbol of one listing. A venue-specific alias wins over a bare one."""
    name = aliases.get(f"{venue}.{base}") or aliases.get(base) or base
    kilo = _KILO.fullmatch(name)      # Hyperliquid's kPEPE is 1000PEPE elsewhere
    return "1000" + kilo.group(1) if kilo else name


def groups(markets: list[Market], aliases: dict[str, str],
           only: Optional[set[str]] = None) -> dict[str, list[Market]]:
    """Canonical symbol -> its listings, for symbols listed on two or more venues.

    `only` restricts the result to those canonical symbols, case-insensitive but
    after aliases (write `1000PEPE`, not HL's `kPEPE`);
    None keeps every multi-venue symbol. Filtering here rather than after the
    fact keeps discovery, the pair count and the live feeds on one universe.
    """
    keep = None if only is None else {s.strip().upper() for s in only if s.strip()}
    by: dict[str, list[Market]] = defaultdict(list)
    for m in markets:
        by[canon(m.venue, m.base, aliases)].append(m)
    return {name: sorted(ms, key=lambda m: m.id) for name, ms in sorted(by.items())
            if len({m.venue for m in ms}) > 1 and (keep is None or name.upper() in keep)}


def pairs(listings: list[Market]) -> list[tuple[Market, Market]]:
    return [(a, b) for a, b in itertools.combinations(listings, 2) if a.venue != b.venue]
