"""Shared quote loading, Parquet + snappy historical caching, and center warmup."""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from . import sim, store

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_ROOT = ROOT / "logs" / "xbooks"
DEFAULT_QUOTE_CACHE = ROOT / "logs" / "xcache" / "quotes"


def cache_dir_for(data_root: Path) -> Path:
    """Quote cache beside `data_root`: the shared default for logs/xbooks, else `<parent>/xcache/quotes`."""
    if data_root.resolve() == DEFAULT_DATA_ROOT.resolve():
        return DEFAULT_QUOTE_CACHE
    return data_root.parent / "xcache" / "quotes"


def day_start_ts(day: str) -> int:
    """Return UTC midnight epoch seconds for YYYY-MM-DD."""
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def normalize_days(days: Sequence[str]) -> list[str]:
    """Return sorted unique UTC day strings."""
    return sorted(dict.fromkeys(days))


def warmup_start_ts(sorted_days: Sequence[str], p: sim.Params, warmup: bool) -> Optional[int]:
    """Return start timestamp for center warmup (or None when warmup is disabled)."""
    if not sorted_days or not warmup or p.window <= 0:
        return None
    return day_start_ts(sorted_days[0])


def warmup_days(first_day: str, window: int) -> list[str]:
    """Return UTC days strictly before `first_day` overlapping `[day_start - window, day_start)`."""
    if window <= 0:
        return []
    start_ts = day_start_ts(first_day)
    cur = datetime.fromtimestamp(start_ts - window, tz=timezone.utc).date()
    end = datetime.fromtimestamp(start_ts, tz=timezone.utc).date()
    out: list[str] = []
    while cur < end:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _func_bytes(fn: Any) -> bytes:
    try:
        return inspect.getsource(fn).encode("utf-8")
    except (OSError, TypeError):
        code = getattr(fn, "__code__", None)
        if code is not None:
            return bytes(code.co_code) + repr(code.co_consts).encode("utf-8")
        return repr(fn).encode("utf-8")


@lru_cache(maxsize=16)
def _hash_funcs(decode_fn: Any, vwap_fn: Any, quote_fn: Any) -> str:
    h = hashlib.sha256()
    for name, fn in (("decode", decode_fn), ("vwap", vwap_fn), ("quote", quote_fn)):
        body = _func_bytes(fn)
        h.update(f"{name}:{len(body)}:".encode("utf-8"))
        h.update(body)
    return h.hexdigest()


def quote_code_hash() -> str:
    """Hash of decode/vwap/quote implementations; changes invalidate Parquet quote caches."""
    return _hash_funcs(store.decode, sim.vwap, sim.quote)


def cache_key_info(
    market_id: str,
    day: str,
    p: sim.Params,
    source_size: int,
    source_mtime_ns: int,
    code_hash: Optional[str] = None,
) -> tuple[str, dict[str, str]]:
    """Compute short cache key digest and human-inspectable Parquet schema metadata."""
    resolved_hash = quote_code_hash() if code_hash is None else code_hash
    payload = {
        "code_hash": resolved_hash,
        "day": day,
        "market": market_id,
        "max_age_ms": int(p.max_age_ms),
        "notional": repr(float(p.notional)),
        "source_mtime_ns": int(source_mtime_ns),
        "source_size": int(source_size),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    metadata = {
        "cache_key": digest,
        "cache_key_json": canonical,
        "market": market_id,
        "day": day,
        "notional": str(payload["notional"]),
        "max_age_ms": str(payload["max_age_ms"]),
        "source_size": str(payload["source_size"]),
        "source_mtime_ns": str(payload["source_mtime_ns"]),
        "code_hash": resolved_hash,
    }
    return digest, metadata


def cache_path_for(cache_dir: Path, day: str, market_id: str, key: str) -> Path:
    """Return Parquet cache path `<cache_dir>/<day>/<market>.<key>.parquet`."""
    return cache_dir / day / f"{market_id}.{key}.parquet"


def _decode_day(root: Path, day: str, market_id: str, p: sim.Params) -> dict[int, sim.Quote]:
    out: dict[int, sim.Quote] = {}
    for ts, age_ms, bids, asks in store.read(root, day, market_id):
        if 0 <= age_ms <= p.max_age_ms:
            q = sim.quote(store.decode(bids), store.decode(asks), p.notional)
            if q is not None:
                out[ts] = q
    return out


def atomic_write(path: Path, writer: Callable[[Path], None]) -> None:
    """Write `path` via a unique temp file in the same directory and atomic replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        writer(tmp_path)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _write_parquet(path: Path, quotes: dict[int, sim.Quote], metadata: Mapping[str, str]) -> None:
    # Lazy import keeps PyArrow C++ thread pools uninitialized before multiprocessing fork().
    import pyarrow as pa
    import pyarrow.parquet as pq

    rows = sorted(quotes.items())
    t_col = [r[0] for r in rows]
    bid_col = [r[1][0] for r in rows]
    ask_col = [r[1][1] for r in rows]
    sell_col = [r[1][2] for r in rows]
    buy_col = [r[1][3] for r in rows]
    schema = pa.schema(
        [
            ("t", pa.int64()),
            ("bid", pa.float64()),
            ("ask", pa.float64()),
            ("sell", pa.float64()),
            ("buy", pa.float64()),
        ],
        metadata={k.encode("utf-8"): v.encode("utf-8") for k, v in metadata.items()},
    )
    table = pa.table(
        {
            "t": pa.array(t_col, type=pa.int64()),
            "bid": pa.array(bid_col, type=pa.float64()),
            "ask": pa.array(ask_col, type=pa.float64()),
            "sell": pa.array(sell_col, type=pa.float64()),
            "buy": pa.array(buy_col, type=pa.float64()),
        },
        schema=schema,
    )
    atomic_write(path, lambda tmp_path: pq.write_table(table, tmp_path, compression="snappy"))


def _read_parquet(
    path: Path, expected_key: str, expected_json: str
) -> Optional[dict[int, sim.Quote]]:
    import pyarrow as pa
    import pyarrow.parquet as pq

    try:
        table = pq.read_table(path, use_threads=False)
    except (OSError, pa.ArrowException, ValueError):
        return None
    meta = table.schema.metadata or {}
    if meta.get(b"cache_key") != expected_key.encode("utf-8"):
        return None
    if meta.get(b"cache_key_json") != expected_json.encode("utf-8"):
        return None
    if tuple(table.column_names) != ("t", "bid", "ask", "sell", "buy"):
        return None
    t_col: list[int] = table.column("t").to_pylist()
    bid_col: list[float] = table.column("bid").to_pylist()
    ask_col: list[float] = table.column("ask").to_pylist()
    sell_col: list[float] = table.column("sell").to_pylist()
    buy_col: list[float] = table.column("buy").to_pylist()
    return dict(zip(t_col, zip(bid_col, ask_col, sell_col, buy_col)))


def load_day_quotes(
    root: Path,
    day: str,
    market_id: str,
    p: sim.Params,
    *,
    cache_dir: Optional[Path] = DEFAULT_QUOTE_CACHE,
) -> dict[int, sim.Quote]:
    """Load one UTC day's quotes; cache compressed `.csv.gz` days, never plain `.csv`."""
    plain = root / day / f"{market_id}.csv"
    if plain.exists():
        return _decode_day(root, day, market_id, p)
    packed = plain.with_suffix(".csv.gz")
    if not packed.exists():
        return {}
    if cache_dir is None:
        return _decode_day(root, day, market_id, p)
    try:
        st = packed.stat()
    except FileNotFoundError:
        return {}
    key, meta = cache_key_info(market_id, day, p, st.st_size, st.st_mtime_ns)
    pq_path = cache_path_for(cache_dir, day, market_id, key)
    if pq_path.exists():
        cached = _read_parquet(pq_path, key, meta["cache_key_json"])
        if cached is not None:
            return cached
    quotes = _decode_day(root, day, market_id, p)
    _write_parquet(pq_path, quotes, meta)
    return quotes


def load_quotes(
    root: Path,
    days: Sequence[str],
    market_id: str,
    p: sim.Params,
    *,
    cache_dir: Optional[Path] = DEFAULT_QUOTE_CACHE,
    warmup: bool = True,
) -> dict[int, sim.Quote]:
    """Load quotes across `days`, optionally prepending `p.window` seconds of pre-start warmup."""
    sorted_days = normalize_days(days)
    if not sorted_days:
        return {}
    out: dict[int, sim.Quote] = {}
    start_ts = warmup_start_ts(sorted_days, p, warmup)
    if start_ts is not None:
        lo = start_ts - p.window
        for wday in warmup_days(sorted_days[0], p.window):
            day_q = load_day_quotes(root, wday, market_id, p, cache_dir=cache_dir)
            for ts, q in day_q.items():
                if lo <= ts < start_ts:
                    out[ts] = q
    for day in sorted_days:
        out.update(load_day_quotes(root, day, market_id, p, cache_dir=cache_dir))
    return out
