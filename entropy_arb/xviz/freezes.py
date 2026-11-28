"""Frozen parameters and their out-of-sample forward test (after tools/forward_replay.py).

A freeze is one pair + full params + the fee snapshot + `freeze_ts` + the
in-sample baseline, written once to `<dir>/<id>.json` and never rewritten or
deleted from here. Re-freezing a pair supersedes its active freeze by adding a
`<id>.superseded.json` marker beside it, so the original file stays untouched.

`freeze_ts` is always the newest tick both legs have on disk, never a time the
client picked. The forward replay may read `window` seconds before it to warm
the center, but only trades on ticks after it.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any, Mapping, Optional

from entropy_arb.cross import sim, store
from entropy_arb.cross.backtest import FEES_PATH, PairReplay, load_fee_discounts, resolve_fees
from entropy_arb.cross.quotes import ROOT, atomic_write, cache_dir_for, load_quotes

from . import views

FREEZES_DIR = ROOT / "logs" / "xviz" / "freezes"
TARGET_HOURS = 72.0          # go-live checklist 1.1 forward-test reference
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
BASELINE_KEYS = ("usd_day", "usd", "rounds", "wins", "win_rate", "hours", "hold_min", "worst_usd",
                 "ex_best_usd", "ex_best_usd_day", "exits", "small", "funding_warn")


class FreezeError(ValueError):
    pass


def _last_row_ts(path: Path) -> Optional[int]:
    """Timestamp of the last complete row of a plain CSV, reading only its tail."""
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - 65536))
        tail = f.read()
    for line in reversed(tail[: tail.rfind(b"\n") + 1].splitlines()):
        head = line.split(b",", 1)[0]
        if head.isdigit():
            return int(head)
    return None


def last_tick(root: Path, market: str) -> Optional[int]:
    """Newest tick `market` has written to disk."""
    for day in reversed(store.days(root)):
        plain = root / day / f"{market}.csv"
        if plain.exists():
            ts = _last_row_ts(plain)
        else:
            ts = max((r[0] for r in store.read(root, day, market)), default=None)
        if ts is not None:
            return ts
    return None


def current_fees(root: Path, a: str, b: str, fees_path: Path = FEES_PATH) -> dict[str, float]:
    """Each leg's taker fee (bps) under today's `fees.yaml` and its newest manifest listing."""
    found = {}
    for day in reversed(store.days(root)):
        for m in store.read_manifest(root, day)[1]:
            if m.id in (a, b) and m.id not in found:
                found[m.id] = m
        if len(found) == 2:
            break
    if len(found) < 2:
        raise FreezeError(f"{a} / {b} not in any recorded manifest")
    return resolve_fees(found.values(), load_fee_discounts(fees_path))


def _write_json(path: Path, obj: Any) -> None:
    def write(tmp: Path) -> None:
        tmp.write_text(json.dumps(obj, indent=1))
    atomic_write(path, write)


def params_of(rec: Mapping[str, Any]) -> tuple[sim.Params, float]:
    raw = rec["params"]
    return sim.Params(**{f.name: raw[f.name] for f in fields(sim.Params)}), float(raw["entry"])


class Freezes:
    def __init__(self, path: Path, data_root: Path, fees_path: Path = FEES_PATH) -> None:
        self.dir, self.data_root, self.fees_path = path, data_root, fees_path

    def _marker(self, fid: str) -> Path:
        return self.dir / f"{fid}.superseded.json"

    def records(self) -> list[dict[str, Any]]:
        """Every freeze, newest first, with its status and superseded marker."""
        out = []
        for path in self.dir.glob("*.json"):
            if path.name.endswith(".superseded.json"):
                continue
            rec = json.loads(path.read_text())
            marker = self._marker(rec["id"])
            sup = json.loads(marker.read_text()) if marker.exists() else None
            out.append({**rec, "status": "superseded" if sup else "active", "superseded": sup})
        out.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
        return out

    def get(self, fid: str) -> dict[str, Any]:
        if not _ID.fullmatch(fid) or fid.endswith(".superseded"):
            raise FreezeError(f"bad freeze id {fid!r}")
        rec = next((r for r in self.records() if r["id"] == fid), None)
        if rec is None:
            raise KeyError(fid)
        return rec

    def create(self, run_id: str, row: Mapping[str, Any], p: sim.Params, entry: float,
               baseline: Mapping[str, Any], days: list[str]) -> dict[str, Any]:
        """Freeze `p`/`entry` for one pair at the newest tick both legs have on disk."""
        a, b = row["a"], row["b"]
        ticks = [last_tick(self.data_root, m) for m in (a, b)]
        if None in ticks:
            raise FreezeError(f"no recorded ticks for {a} / {b}")
        fees = current_fees(self.data_root, a, b, self.fees_path)
        now = time.time()
        pair_slug = row["id"].replace("~", "--")
        fid = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime(now))}-{pair_slug}"
        rec = {
            "id": fid, "pair": row["id"], "symbol": row["symbol"], "a": a, "b": b, "run": run_id,
            "created_at": now, "freeze_ts": min(t for t in ticks if t is not None),
            "params": {**asdict(p), "entry": entry},
            "fees": fees, "fee_rt": 2 * (fees[a] + fees[b]),
            "baseline": {**{k: baseline[k] for k in BASELINE_KEYS}, "days": days},
        }
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{fid}.json"
        if path.exists():
            raise FreezeError(f"freeze {fid} already exists; retry in a second")
        olds = [r for r in self.records() if r["pair"] == row["id"] and r["status"] == "active"]
        _write_json(path, rec)
        path.chmod(0o444)
        for old in olds:
            _write_json(self._marker(old["id"]), {"at": now, "by": fid})
        return {**rec, "status": "active", "superseded": None}

    def forward(self, rec: Mapping[str, Any]) -> dict[str, Any]:
        """Replay after `freeze_ts` with the frozen params and fees; the chart starts `window` earlier."""
        p, entry = params_of(rec)
        ft, root = int(rec["freeze_ts"]), self.data_root
        days = [d for d in store.days(root) if d >= store.day_of(ft - p.window)]
        qa, qb = (load_quotes(root, days, m, p, cache_dir=cache_dir_for(root), warmup=False)
                  for m in (rec["a"], rec["b"]))
        fwd = sim.spreads(qa, qb, p, start_ts=ft + 1)           # trades only on ticks after the freeze
        rounds = sim.simulate(qa, qb, fwd, entry, rec["fee_rt"], p) if fwd.t else []
        stats = sim.describe(fwd, p)
        chart = sim.spreads(qa, qb, p, start_ts=ft - p.window)  # same centers, earlier start for context
        rep = PairReplay(rec["symbol"], rec["a"], rec["b"], rec["a"].partition(".")[0],
                         rec["b"].partition(".")[0], rec["fee_rt"], chart, stats, {entry: rounds}, {})
        detail = views.pair_detail(rep, entry, p)
        hours = detail["kpi"]["hours"]
        return {**detail, "freeze_ts": ft, "forward_hours": hours,
                "elapsed_hours": (time.time() - ft) / 3600,
                "progress_pct": min(100.0, hours / TARGET_HOURS * 100)}

    def summary(self, rec: Mapping[str, Any], with_forward: bool) -> dict[str, Any]:
        """A freeze plus fee drift, the pair's supersede count and (optionally) its forward KPIs."""
        try:
            now_fees = current_fees(self.data_root, rec["a"], rec["b"], self.fees_path)
            fee_now: Optional[float] = 2 * (now_fees[rec["a"]] + now_fees[rec["b"]])
        except FreezeError:
            fee_now = None
        out = {**rec, "fee_rt_now": fee_now,
               "fee_changed": fee_now is not None and abs(fee_now - rec["fee_rt"]) > 1e-9,
               "superseded_count": sum(r["pair"] == rec["pair"] and r["status"] == "superseded"
                                       for r in self.records()),
               "target_hours": TARGET_HOURS}
        if with_forward:
            fwd = self.forward(rec)
            out.update({k: fwd[k] for k in ("forward_hours", "elapsed_hours", "progress_pct")})
            out["forward_kpi"] = fwd["kpi"]
        return out
