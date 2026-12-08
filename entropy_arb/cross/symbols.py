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
_SCALED = re.compile(r"(10{3,})([A-Z0-9]+)|([A-Z0-9]+?)(10{3,})")   # 1000PEPE, SHIB1000


@dataclass(frozen=True)
class Market:
    venue: str                        # hl, hl-io, hl-xyz, lighter, lighter-rh, arcus
    base: str                         # the venue's ticker, dex prefix stripped
    native: str                       # what its API subscribes by: coin / market id / ticker
    fee_bps: Optional[float] = None   # base-tier taker fee, when the venue publishes one
    ct: float = 1.0                   # one unit of the venue's size, in the unit its price quotes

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


def split_unit(name: str) -> tuple[str, int]:
    """(token, how many tokens one quoted price is for): 1000PEPE -> (PEPE, 1000).
    Lets a venue quoting PEPE pair with one quoting 1000PEPE; prices differ by the unit."""
    hit = _SCALED.fullmatch(name)
    if not hit:
        return name, 1
    return (hit.group(2), int(hit.group(1))) if hit.group(1) else (hit.group(3), int(hit.group(4)))


def symbol(venue: str, base: str, aliases: dict[str, str]) -> str:
    """The token a listing trades, whatever multiple of it the venue quotes."""
    return split_unit(canon(venue, base, aliases))[0]


def groups(markets: list[Market], aliases: dict[str, str],
           only: Optional[set[str]] = None) -> dict[str, list[Market]]:
    """Canonical symbol -> its listings, for symbols listed on two or more venues.

    `only` restricts the result to those canonical symbols, case-insensitive but
    after aliases and unit prefixes (write `PEPE` for HL's `kPEPE` and `1000PEPE`);
    None keeps every multi-venue symbol. Filtering here rather than after the
    fact keeps discovery, the pair count and the live feeds on one universe.
    """
    keep = None if only is None else {s.strip().upper() for s in only if s.strip()}
    by: dict[str, list[Market]] = defaultdict(list)
    for m in markets:
        by[symbol(m.venue, m.base, aliases)].append(m)
    return {name: sorted(ms, key=lambda m: m.id) for name, ms in sorted(by.items())
            if len({m.venue for m in ms}) > 1 and (keep is None or name.upper() in keep)}


def pairs(listings: list[Market]) -> list[tuple[Market, Market]]:
    return [(a, b) for a, b in itertools.combinations(listings, 2) if a.venue != b.venue]
