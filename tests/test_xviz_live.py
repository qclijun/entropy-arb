from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import threading
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from entropy_arb.cross import quotes, sim, store
from entropy_arb.cross.symbols import Market
from entropy_arb.xviz import server
from entropy_arb.xviz.live import Live, Tail

ROOT = Path(__file__).resolve().parents[1]
D1, D2 = "2026-01-05", "2026-01-06"
S2 = 1767657600                 # 2026-01-06 00:00 UTC
P = sim.Params(window=600)
HL, AR, LI = Market("hl", "ZZTEST", "ZZTEST", 1.0), Market("arcus", "ZZTEST", "ZZTEST", 1.0), \
    Market("lighter", "ZZTEST", "ZZTEST", 1.0)
PAIR = "arcus.ZZTEST~hl.ZZTEST"


def _mid(m: str, t: int) -> float:
    return 100 * (1 + 0.003 * math.sin(t / 400)) if m.startswith("hl") else 100.0


def _line(m: str, t: int, age: int = 100) -> str:
    mid = _mid(m, t)
    return f"{t},{age},{mid - 0.005:.4f}:1000,{mid + 0.005:.4f}:1000\n"


def _append(root: Path, m: str, t: int, text: str | None = None) -> None:
    path = root / store.day_of(t) / f"{m}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a") as f:
        f.write((store.HEADER if new else "") + (text if text is not None else _line(m, t)))


def _manifest(root: Path, day: str, ms: list[Market]) -> None:
    store.write_manifest(root, day, ms, {"interval": 10, "depth_usd": 25000})


def test_tail_skips_torn_line_until_completed_and_follows_inode(tmp_path):
    path = tmp_path / "m.csv"
    path.write_text(store.HEADER + "10,1,1:1,2:1\n20,1,1:1,2:1\n30,1,1:")
    tail = Tail(path)
    assert [r[0] for r in tail.read()] == [10, 20]
    offset = tail.offset
    assert offset == len((store.HEADER + "10,1,1:1,2:1\n20,1,1:1,2:1\n").encode())
    assert tail.read() == [] and tail.offset == offset          # torn row: not parsed, not consumed
    with path.open("a") as f:
        f.write("1,2:1\n")
    assert tail.read() == [(30, 1, "1:1", "2:1")]
    path.unlink()
    path.write_text(store.HEADER + "40,1,1:1,2:1\n")             # replaced file: new inode, offset 0
    assert [r[0] for r in tail.read()] == [40]


def test_tail_resets_when_same_inode_file_shrinks_below_offset(tmp_path):
    # Inode reuse after unlink/recreate can keep the old inode with a shorter file;
    # write_text truncates in place (same inode), which reproduces that deterministically.
    path = tmp_path / "m.csv"
    path.write_text(store.HEADER + "10,1,1:1,2:1\n20,1,1:1,2:1\n")
    tail = Tail(path)
    assert [r[0] for r in tail.read()] == [10, 20]
    path.write_text(store.HEADER + "40,1,1:1,2:1\n")
    assert [r[0] for r in tail.read()] == [40]


def test_rescan_waits_for_the_late_leg_and_stall(tmp_path):
    _manifest(tmp_path, D2, [HL, AR])
    for t in range(S2, S2 + 600, 10):
        _append(tmp_path, HL.id, t)
        _append(tmp_path, AR.id, t)
    live = Live(tmp_path, P)
    live.cold_load(S2 + 591)
    t = S2 + 600
    _append(tmp_path, HL.id, t)                                  # arcus has not written this tick yet
    live.scan(t + 1)
    assert live.missing(t)
    assert live.pairs[PAIR].cur[0] == t - 10                     # never advance past the slower leg
    _append(tmp_path, AR.id, t)
    live.scan(t + 3)
    assert not live.missing(t) and live.pairs[PAIR].cur[0] == t
    assert not live.stalled(t + 30) and live.stalled(t + 31)
    snap = live.snapshot(t + 31)
    assert snap["stalled"] and snap["pairs"][0]["id"] == PAIR


def test_day_roll_after_compress_past_keeps_center_continuous(tmp_path):
    _manifest(tmp_path, D1, [HL, AR])
    first = S2 - 1500
    for t in range(first, S2 - 900, 10):
        _append(tmp_path, HL.id, t)
        _append(tmp_path, AR.id, t)
    live = Live(tmp_path, P)
    live.cold_load(S2 - 905)
    centers: dict[int, tuple[float, float | None]] = {}
    for k, t in enumerate(range(S2 - 900, S2 + 900, 10)):
        if t == S2:                                              # midnight: yesterday's last rows land unseen,
            store.compress_past(tmp_path, D2)                    # then compress_past deletes the plain csv
            assert not (tmp_path / D1 / f"{HL.id}.csv").exists()
            _manifest(tmp_path, D2, [HL, AR])
        if t >= S2 or (k % 7 and t < S2 - 30):                   # some day-1 ticks, and its last 3, are never scanned live
            _append(tmp_path, HL.id, t)
            if k % 5 == 0:                                       # arcus lands after the +1 s scan
                live.scan(t + 1)
            _append(tmp_path, AR.id, t)
            live.scan(t + 3)
        else:
            _append(tmp_path, HL.id, t)
            _append(tmp_path, AR.id, t)
        cur = live.pairs[PAIR].cur
        centers[cur[0]] = (cur[1], cur[4])
    assert live.day == D2
    assert min(live.ts[HL.id]) >= S2 - P.window                  # yesterday trimmed to the warmup window
    qa = quotes.load_quotes(tmp_path, [D2], AR.id, P, cache_dir=None)   # pair leg a is arcus
    qb = quotes.load_quotes(tmp_path, [D2], HL.id, P, cache_dir=None)
    batch = sim.spreads(qa, qb, P, start_ts=S2)
    assert batch.t[0] == S2 and batch.center[0] is not None
    for t, mid, c in zip(batch.t, batch.mid, batch.center):
        assert centers[t] == (mid, c)                            # bit-identical to the batch replay


def test_manifest_mtime_change_adds_markets_from_offset_zero(tmp_path):
    _manifest(tmp_path, D2, [HL, AR])
    for t in range(S2, S2 + 300, 10):
        for m in (HL, AR, LI):
            _append(tmp_path, m.id, t)
    live = Live(tmp_path, P)
    live.cold_load(S2 + 291)
    assert set(live.pairs) == {PAIR}
    _manifest(tmp_path, D2, [LI])                                # rediscover adds lighter mid-day
    path = tmp_path / D2 / store.MANIFEST
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1_000_000))
    live.scan(S2 + 295)
    assert {"arcus.ZZTEST~lighter.ZZTEST", "hl.ZZTEST~lighter.ZZTEST"} <= set(live.pairs)
    assert live.seen[LI.id] == S2 + 290 and len(live.ts[LI.id]) == 30


def test_warming_up_then_first_snapshot_and_keepalive(tmp_path, monkeypatch):
    gate = threading.Event()
    real = Live.cold_load

    def slow(self, now):
        gate.wait(10)
        real(self, now)

    monkeypatch.setattr(Live, "cold_load", slow)
    monkeypatch.setattr(server, "KEEPALIVE_S", 0.2)
    (tmp_path / "runs").mkdir()

    async def go() -> None:
        async with TestClient(TestServer(server.make_app(tmp_path / "runs", tmp_path / "xbooks"))) as c:
            assert (await (await c.get("/api/live")).json()) == {"status": "warming_up"}
            assert (await c.get("/api/runs")).status == 200       # history keeps serving
            sse = await c.get("/api/events")
            lines = []
            while ": keepalive" not in lines:
                lines.append((await asyncio.wait_for(sse.content.readline(), 5)).decode().rstrip("\n"))
            assert 'data: {"status": "warming_up"}' in lines
            gate.set()
            while True:
                line = (await asyncio.wait_for(sse.content.readline(), 5)).decode()
                if line.startswith("data: ") and '"ready"' in line:
                    break
            assert (await (await c.get("/api/live")).json())["status"] == "ready"
            sse.close()

    asyncio.run(go())


def _two_day_fixture(root: Path) -> None:
    _manifest(root, D1, [HL, AR])
    _manifest(root, D2, [HL, AR])
    for t in range(S2 - 6 * 3600, S2 + 3 * 3600, 10):
        if S2 - 3600 <= t < S2 - 3000:
            continue                                             # an hour-scale hole
        _append(root, HL.id, t)
        _append(root, AR.id, t)
    store.compress_past(root, D2)


def test_detail_with_today_reuses_hot_zone_unless_depth_params_change(tmp_path, monkeypatch):
    data = tmp_path / "xbooks"
    _two_day_fixture(data)
    out = tmp_path / "runs" / "r1" / "result.json"
    subprocess.run([sys.executable, str(ROOT / "tools" / "xbacktest.py"), "--data", str(data), "--out", str(out),
                    "--entry", "10", "--window", "1800", "--jobs", "1"], check=True, capture_output=True)
    run = json.loads(out.read_text())
    assert run["days"] == [D1, D2]
    live = Live(data)
    live.cold_load(S2 + 3 * 3600 + 5)
    assert live.day == D2

    decoded: list[tuple[str, str]] = []
    real = quotes._decode_day

    def spy(root, day, market_id, p):
        decoded.append((day, market_id))
        return real(root, day, market_id, p)

    monkeypatch.setattr(quotes, "_decode_day", spy)
    hot = server.compute_pair(run, PAIR, live=live)
    assert (D2, HL.id) not in decoded and (D2, AR.id) not in decoded
    cold = server.compute_pair(run, PAIR)
    assert (D2, HL.id) in decoded
    assert hot["series"] == cold["series"] and hot["kpi"] == cold["kpi"] and hot["rounds"] == cold["rounds"]

    decoded.clear()
    before = {m: len(q) for m, q in live.quotes.items()}
    tuned = server.compute_pair(run, PAIR, server.views.params_from({**run["params"], "notional": 1000.0}),
                                10.0, live)
    assert (D2, HL.id) in decoded and (D2, AR.id) in decoded       # re-read both legs' plain CSV
    assert {m: len(q) for m, q in live.quotes.items()} == before    # hot zone untouched
    assert tuned["tuned"]
