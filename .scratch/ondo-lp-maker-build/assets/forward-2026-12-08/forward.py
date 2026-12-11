"""Forward screen: replay the signed live config (d4, $20/$60) on other markets and sessions.

    uv run python .scratch/ondo-lp-maker-build/assets/forward-2026-12-08/forward.py check
    uv run python .scratch/ondo-lp-maker-build/assets/forward-2026-12-08/forward.py run SNDK CRCL ...

Latency = the S8-calibrated v6-lag-on model (S8 live RTT / Lighter place quantiles, E5 step-lag
residual, fast cancel). No live orders outside the weekends, so the Ondo clock offset cannot be
fitted per window: a constant DELTA_MS is used (`check` measures its effect on S8). Rewards: k=0 on
a 1 s grid, budget $6,250 per market (20 eligible markets). Correct with reward x0.62, cost x2/x2.7.
"""
import asyncio
import copy
import dataclasses
import datetime as dt
import json
import math
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
os.environ.setdefault("SEG", "s8")
sys.path[:0] = [str(ROOT), str(HERE.parent / "fast-cancel"), str(HERE.parent / "sweep-2026-12-08")]
import replay_e5 as R  # noqa: E402
import reward as RR  # noqa: E402
from diag_lag import extract_live_e5_quantiles  # noqa: E402
from entropy_arb.maker import rewards as RW  # noqa: E402
from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.tick_replay import (LatencyModel, load_lighter_alive_ts,  # noqa: E402
                                           load_lighter_ticks, load_ondo_raw, run_tick_replay)

ET = ZoneInfo("America/New_York")
DELTA_MS = float(os.environ.get("DELTA_MS", "80"))
S8_T0, S8_T1 = 1796526753.0, 1796590742.0


def et_ts(day, time):
    return dt.datetime.fromisoformat(f"{day}T{time}").replace(tzinfo=ET).timestamp()


def build_sessions(first, last):
    """ET date -> session -> [start, end); night belongs to the date it ends on."""
    out = {}
    day = dt.date.fromisoformat(first)
    last_day = dt.date.fromisoformat(last)
    while day <= last_day:
        key = day.isoformat()
        previous = (day - dt.timedelta(days=1)).isoformat()
        out[key] = {
            "night": (et_ts(previous, "20:00"), et_ts(key, "04:00")),
            "pre": (et_ts(key, "04:00"), et_ts(key, "09:30")),
            "rth": (et_ts(key, "09:30"), et_ts(key, "16:00")),
            "after": (et_ts(key, "16:00"), et_ts(key, "20:00")),
        }
        day += dt.timedelta(days=1)
    return out


CONTROL_SESSIONS = {
    "2026-12-06": {"wknd": (et_ts("2026-12-06", "00:20"), et_ts("2026-12-06", "20:00"))},
}
SESSIONS = build_sessions("2026-12-07", "2026-12-10")
ALL_SESSIONS = {**CONTROL_SESSIONS, **SESSIONS}
# symbol -> (tick dir, ondo qty step, lighter qty step, lighter min qty), from the public APIs 12-08


def reward_by_minute(snaps, ours, live, k=0.0):
    """Exact per-minute contributions using the same bands and competitor removal as rewards.py."""
    out: dict = {}
    for snap in snaps:
        rested = list(live[snap.ts])
        shares = (RW.snapshot_shares(ours[snap.ts], {}, k, RW.competitor_levels(snap.levels, rested))
                  if snap.levels else
                  RW.snapshot_shares(ours[snap.ts], RW.competitor_depth(snap.depth, rested), k))
        weighted = {side: sum(RW.BANDS[b][2] * shares[(side, b)] for b in range(len(RW.BANDS)))
                    for side in RW.SIDES}
        share = (weighted["buy"] + weighted["sell"]) / 2
        minute = int(snap.ts // 60) * 60
        reward = RR.BUDGET * share * snap.weight / RW.WEEK_MINUTES
        out[minute] = out.get(minute, 0.0) + reward
    return out


def economics(reward, net, multiplier=2.0):
    adjusted_reward = 0.62 * reward
    cost = -multiplier * net
    ratio = adjusted_reward / cost if cost > 0 else None
    adjusted_net = adjusted_reward - cost
    # A trading profit needs no reward to clear the economic hurdle; R/C is then undefined.
    ratio_ok = ratio >= 1.5 if ratio is not None else adjusted_net > 0
    return adjusted_reward, cost, ratio, adjusted_net, ratio_ok


def top10_share(minute_rewards):
    total = sum(minute_rewards)
    return sum(sorted(minute_rewards, reverse=True)[:10]) / total if total > 0 else None


def day_passes(row):
    if row["status"] != "ok":
        return False
    *_, adjusted_net, ratio_ok = economics(row["reward"], row["net"])
    return adjusted_net > 0 and ratio_ok


def longest_pass_streak(rows):
    best = current = 0
    previous = None
    for row in sorted(rows, key=lambda r: r["day"]):
        day = dt.date.fromisoformat(row["day"])
        passes = day_passes(row) and (previous is None or day - previous == dt.timedelta(days=1))
        current = current + 1 if passes else 0
        best = max(best, current)
        previous = day
    return best


def summarise(rows):
    """Aggregate valid observations per symbol/session and apply ticket 18's frozen gate."""
    grouped: dict = {}
    for row in rows:
        grouped.setdefault((row["symbol"], row["session"]), []).append(row)
    out = []
    for (symbol, session), cells in sorted(grouped.items()):
        assert len({c["day"] for c in cells}) == len(cells), f"duplicate day for {symbol}/{session}"
        valid = [c for c in cells if c["status"] in ("ok", "no_quotes")]
        reward = sum(c["reward"] for c in valid)
        net = sum(c["net"] for c in valid)
        _, _, ratio2, adjusted_net2, ratio2_ok = economics(reward, net, 2.0)
        adjusted_net27 = economics(reward, net, 2.7)[3]
        concentration = top10_share([r for c in valid for r in c["minute_rewards"]])
        streak = longest_pass_streak(cells)
        fills = sum(c["fills"] for c in valid)
        go = (streak >= 3 and fills >= 30 and ratio2_ok and adjusted_net2 > 0
              and concentration is not None and concentration < 0.40)
        out.append({
            "symbol": symbol, "session": session, "days": len(cells), "valid_days": len(valid),
            "fills": fills, "reward": reward, "net": net, "ratio2": ratio2,
            "adjusted_net2": adjusted_net2, "adjusted_net27": adjusted_net27,
            "top10_share": concentration, "longest_pass_streak": streak, "go": go,
        })
    return out
MARKETS = {
    "SNDK": ("logs/ticks", 0.001, 0.0001, 0.028),
    "CRCL": ("logs/ticks-candidates", 0.1, 0.001, 0.065),
    "AMD": ("logs/ticks-candidates", 0.01, 0.0001, 0.01),
    "XAG": ("logs/ticks-candidates", 0.01, 0.01, 0.08),
    "DRAM": ("logs/ticks-candidates", 0.1, 0.001, 0.1),
}
QUOTE = {"size_usd": 20.0, "pos_cap_usd": 60.0, "t_stale_book_sec": 90}  # d_* come from the live config
D3 = {"d_target_bps": 3, "d_min_bps": 2, "d_max_bps": 4.5, "d_cap_bps": 4.5}  # what S8 ran live
QUOTE_EXTRA: dict = {}


def days(t0, t1):
    """Tick day dirs (UTC dates) covering [t0, t1)."""
    d, out = dt.datetime.fromtimestamp(t0, dt.UTC).date(), []
    while dt.datetime.combine(d, dt.time(), dt.UTC).timestamp() < t1:
        out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def config(sym):
    tdir, oq, lq, lmin = MARKETS[sym]
    cfg, h = load_maker_config(str(ROOT / "live/config-maker.yaml"))
    cfg = copy.deepcopy(cfg)
    cfg["maker"]["market"], cfg["hedge"]["market"] = f"{sym}-USD.P", sym
    cfg["sim"]["qty_step"], cfg["sim"]["price_tick"] = oq, 0.01
    cfg["sim_hedge"]["qty_step"], cfg["sim_hedge"]["min_qty"] = lq, lmin
    cfg["quote"].update(QUOTE, **QUOTE_EXTRA)
    return cfg, h


def latency(cfg):
    rtt_q, place_q, _, _ = extract_live_e5_quantiles(R.LIVE_DB, S8_T0, S8_T1)
    over = dict(R.VARIANTS["v6-lag-on"][1], ondo_rtt_quantiles_ms=rtt_q, lighter_place_quantiles_ms=place_q,
                step_lag_quantiles_ms=R.residual_lag_quantiles(R.HERE / "replay-e5-v5-clock-s90-off-strip.db"))
    return dataclasses.replace(LatencyModel.for_cfg(cfg, urgent_wake=True, fast_cancel=True), **over)


OUT = ROOT / ".scratch/ondo-lp-maker-build/assets/forward-multi-day-2026-12-11"


class DataGapError(RuntimeError):
    """Input files exist but contain no usable Ondo/Lighter stream in the session."""


def replay(job):
    sym, day, sess, t0, t1, tag = job
    tdir = ROOT / MARKETS[sym][0]
    cfg, h = config(sym)
    lat = latency(cfg)
    books, trades, alive = [], [], []
    ticks: Any = ([], [], [], [], [])
    for utc_day in days(t0 - 60, t1):
        b, t = load_ondo_raw(tdir / utc_day / "ondo.raw.tsv.gz", market=cfg["maker"]["market"],
                             t_min=t0, t_max=t1)
        books += b
        trades += t
        lt = load_lighter_ticks(tdir / utc_day / f"lighter.{sym}.csv", t_min=t0, t_max=t1,
                                recv_lag_ms=lat.lighter_ws_ms)
        ticks = tuple(a + b for a, b in zip(ticks, lt))
        alive += load_lighter_alive_ts(tdir / utc_day / "lighter.raw.tsv.gz", t_min=t0 - 60, t_max=t1 + 60)
    if not books or not ticks[0] or not alive:
        raise DataGapError(f"no usable Ondo/Lighter stream for {sym} {day} {sess}")
    books, trades = R.shift_ondo_clock(books, trades, t0, DELTA_MS, 0.0)
    if sym == "SNDK":  # our own live quotes are in the recorded SNDK book
        R.T0, R.T1 = t0, t1
        books = R.strip_own(books, R.live_orders())
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"replay-{sym}-{day}-{sess}{tag}.db"
    path.unlink(missing_ok=True)
    led = Ledger(str(path))
    try:
        rep = asyncio.run(run_tick_replay(f"{sym}-{day}-{sess}", cfg, h, books, trades, ticks, lat,
                                          t_min=t0, t_max=t1, ledger=led, lighter_alive_ts=alive))
    finally:
        led.close()
    return job, path, rep


def missing_inputs(job):
    sym, _, _, t0, t1, _ = job
    tdir = ROOT / MARKETS[sym][0]
    files = [tdir / d / name for d in days(t0 - 60, t1)
             for name in ("ondo.raw.tsv.gz", f"lighter.{sym}.csv", "lighter.raw.tsv.gz")]
    return [str(p.relative_to(ROOT)) for p in files if not p.exists()]


def empty_row(job, status, missing=()):
    sym, day, sess, t0, t1, _ = job
    return {
        "symbol": sym, "day": day, "session": sess, "status": status,
        "missing_inputs": list(missing), "hours": (t1 - t0) / 3600,
        "fills": 0, "places": 0, "notional": 0.0, "net": 0.0, "reward": 0.0,
        "coverage": 0.0, "top10_share": None, "minute_rewards": [], "ledger": None,
        "adjusted_reward": 0.0, "cost2": 0.0, "ratio2": None, "adjusted_net2": 0.0,
        "adjusted_net27": 0.0, "adjusted_net2_per_h": 0.0, "adjusted_net27_per_h": 0.0,
    }


def rewards(sym, results):
    """One raw pass per market/day at 1 s, then score each session's ledger (k=0)."""
    tdir = ROOT / MARKETS[sym][0]
    t0 = min(j[3] for j, *_ in results)
    t1 = max(j[4] for j, *_ in results)
    files = [str(tdir / d / "ondo.raw.tsv.gz") for d in days(t0, t1)]
    snaps = RW.load_depth_raw(files, f"{sym}-USD.P", t0, t1, per_minute=60)
    live = [o for o in RW.load_orders_from_db(str(R.LIVE_DB), f"{sym}-USD.P")
            if o.end > t0 and o.start < t1]
    out = []
    for job, path, rep in results:
        _, day, sess, start, end, _ = job
        sub = [s for s in snaps if start <= s.ts < end]
        lq = RR.quotes_by_ts(sub, live)
        ours = RR.quotes_by_ts(sub, RW.load_orders_from_db(str(path), f"{sym}-USD.P"))
        by_minute = reward_by_minute(sub, ours, lq)
        reward = sum(by_minute.values())
        assert math.isclose(reward, RR.score(sub, ours, lq, 0.0), rel_tol=1e-12, abs_tol=1e-12)
        expected = int(end - start)
        coverage = len(sub) / expected
        status = "ok" if rep.places else "no_quotes"
        if len(sub) != expected:
            status = "data_gap"
        adjusted_reward, cost2, ratio2, adjusted_net2, _ = economics(reward, rep.net_pnl, 2.0)
        adjusted_net27 = economics(reward, rep.net_pnl, 2.7)[3]
        row = {
            "symbol": sym, "day": day, "session": sess, "status": status, "missing_inputs": [],
            "hours": (end - start) / 3600, "fills": rep.fills, "places": rep.places,
            "notional": rep.ondo_notional, "net": rep.net_pnl, "reward": reward,
            "coverage": coverage, "snapshots": len(sub), "expected_snapshots": expected,
            "top10_share": top10_share(list(by_minute.values())),
            "minute_rewards": list(by_minute.values()), "ledger": str(path.relative_to(ROOT)),
            "quoted_hours": rep.quoted_sec / 3600, "reconcile_err": rep.reconcile_err,
            "risk_l2_plus": rep.risk_l2_plus, "bad_quotes": rep.bad_quotes,
            "adjusted_reward": adjusted_reward, "cost2": cost2, "ratio2": ratio2,
            "adjusted_net2": adjusted_net2, "adjusted_net27": adjusted_net27,
            "adjusted_net2_per_h": adjusted_net2 / ((end - start) / 3600),
            "adjusted_net27_per_h": adjusted_net27 / ((end - start) / 3600),
        }
        row["daily_pass"] = day_passes(row)
        out.append(row)
    return out


def fmt(value, digits=3):
    return "n/a" if value is None else f"{value:.{digits}f}"


def render_report(rows):
    summaries = summarise(rows)
    lines = [
        "# 换标的 / 换时段多日前向回放复筛（2026-12-11）", "",
        "配置：d4，$20/$60；v6-lag-on；Ondo 常数时钟偏移 80 ms；k=0，1 s 网格，每市场预算 $6,250。"
        "主口径奖励 ×0.62、成本 ×2，另列成本 ×2.7。", "",
        "判定：单日须为有效数据且修正后净额 >0、R/C(x2)≥1.5（交易已盈利时 R/C 不适用）；"
        "汇总另需最长连续通过 ≥3 天、累计成交 ≥30 笔，并通过整体经济性及前 10 分钟奖励 <40% 的集中度门槛。", "",
        "## 汇总", "",
        "| 标的 | 时段 | 有效日 | 最长连续通过 | 成交 | R/C(x2) | 净额 x2 | 净额 x2.7 | 前10分钟 | GO |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|",
    ]
    for s in summaries:
        lines.append(
            f"| {s['symbol']} | {s['session']} | {s['valid_days']}/{s['days']} | {s['longest_pass_streak']} | "
            f"{s['fills']} | {fmt(s['ratio2'], 2)} | {s['adjusted_net2']:+.4f} | {s['adjusted_net27']:+.4f} | "
            f"{fmt(s['top10_share'], 3)} | {'YES' if s['go'] else 'no'} |")
    lines += [
        "", "## 逐日逐时段", "",
        "| 标的 | ET日期 | 时段 | 状态 | 单日通过 | 成交/挂单 | 名义额 | 回放净额 | 模型奖励 | 修正奖励 | 覆盖 | R/C(x2) | 净额 x2 | 净额 x2/h | 前10分钟 |",
        "|---|---|---|---|:---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    order = {name: i for i, name in enumerate(("wknd", "night", "pre", "rth", "after"))}
    for r in sorted(rows, key=lambda r: (r["symbol"], r["day"], order[r["session"]])):
        lines.append(
            f"| {r['symbol']} | {r['day']} | {r['session']} | {r['status']} | "
            f"{'yes' if r.get('daily_pass') else 'no'} | {r['fills']}/{r['places']} | {r['notional']:.0f} | "
            f"{r['net']:+.4f} | {r['reward']:.4f} | {r.get('adjusted_reward', 0.0):.4f} | "
            f"{r['coverage']:.3f} | {fmt(r.get('ratio2'), 2)} | {r.get('adjusted_net2', 0.0):+.4f} | "
            f"{r.get('adjusted_net2_per_h', 0.0):+.5f} | {fmt(r['top10_share'], 3)} |")
    expected = len(MARKETS) * sum(len(cells) for cells in ALL_SESSIONS.values())
    complete = len(rows) == expected
    decision = ("GO" if any(s["go"] for s in summaries) else "NO-GO") if complete else "PARTIAL"
    lines += [
        "", "## 决策", "", f"**{decision}**（{len(rows)}/{expected} 格；GO 仅表示值得进入硬护栏 + switchback 票。）", "",
        "限制：k 主要来自一个真实结算周；常数时钟偏移与校准误差仍是模型风险；本报告不证明多周 k 校准或扩量条件。"
        "缺失/断档格不进入聚合，no_quotes 是有效但不通过的观测，fills=0 仍与 no_quotes 分开。", "",
    ]
    return "\n".join(lines)


def write_outputs(rows):
    OUT.mkdir(parents=True, exist_ok=True)
    for row in rows:
        row["daily_pass"] = day_passes(row)
        adjusted_reward, cost2, ratio2, adjusted_net2, _ = economics(row["reward"], row["net"], 2.0)
        adjusted_net27 = economics(row["reward"], row["net"], 2.7)[3]
        row.update(adjusted_reward=adjusted_reward, cost2=cost2, ratio2=ratio2,
                   adjusted_net2=adjusted_net2, adjusted_net27=adjusted_net27,
                   adjusted_net2_per_h=adjusted_net2 / row["hours"],
                   adjusted_net27_per_h=adjusted_net27 / row["hours"])
    rows = sorted(rows, key=lambda r: (r["symbol"], r["day"], r["session"]))
    with (OUT / "results.json").open("w") as f:
        json.dump(rows, f, indent=2, allow_nan=False)
    with (OUT / "summary.json").open("w") as f:
        json.dump(summarise(rows), f, indent=2, allow_nan=False)
    (OUT / "report.md").write_text(render_report(rows))


def print_row(row):
    print(f"{row['symbol']:5} {row['day']} {row['session']:6} {row['status']:13} "
          f"fills {row['fills']:4} places {row['places']:5} net ${row['net']:8.4f} "
          f"reward ${row['reward']:7.4f} coverage {row['coverage']:.3f} "
          f"R/C(x2) {fmt(row.get('ratio2'), 2):>6} top10 {fmt(row['top10_share'], 3):>6}", flush=True)


def main(argv):
    if argv[:1] == ["report"]:
        with (OUT / "results.json").open() as f:
            write_outputs(json.load(f))
        return
    if argv[:1] == ["check"]:  # constant clock offset vs the S8 fit (54 fills, -$0.380)
        offsets = [30.0, 130.0]
        with ProcessPoolExecutor(2) as ex:
            for d, res in zip(offsets, ex.map(_check, offsets)):
                rep = res[2]
                print(f"S8 const delta {d:.0f} ms: fills {rep.fills} notional ${rep.ondo_notional:,.0f} "
                      f"net ${rep.net_pnl:.3f}", flush=True)
        return
    syms = argv[1:] or list(MARKETS)
    unknown = set(syms) - set(MARKETS)
    if unknown:
        raise SystemExit(f"unknown markets: {', '.join(sorted(unknown))}")
    rows: list = []
    jobs = [(sym, day, sess, t0, t1, "") for sym in syms
            for day, cells in ALL_SESSIONS.items() for sess, (t0, t1) in cells.items()]
    ready: list = []
    for job in jobs:
        missing = missing_inputs(job)
        if missing:
            row = empty_row(job, "missing_input", missing)
            rows.append(row)
            print_row(row)
        else:
            ready.append(job)
    expected: dict = {}
    for job in ready:
        expected[job[:2]] = expected.get(job[:2], 0) + 1
    completed: dict = {}
    if not ready:
        write_outputs(rows)
        return
    # Six workers fit the measured 1-1.7 GB per process; score each completed day while others run.
    with ProcessPoolExecutor(min(6, len(ready))) as ex:
        futures = {ex.submit(replay, job): job for job in ready}
        for future in as_completed(futures):
            try:
                result = future.result()
            except DataGapError as exc:
                job = futures[future]
                key = job[:2]
                expected[key] -= 1  # the failed cell must not prevent its successful peers being scored
                row = empty_row(job, "data_gap")
                row["error"] = str(exc)
                rows.append(row)
                print_row(row)
                write_outputs(rows)
                continue
            key = result[0][:2]
            group = completed.setdefault(key, [])
            group.append(result)
            if len(group) != expected[key]:
                continue
            scored = rewards(key[0], group)
            rows.extend(scored)
            for row in sorted(scored, key=lambda r: r["session"]):
                print_row(row)
            write_outputs(rows)


def _check(d):
    global DELTA_MS, QUOTE_EXTRA
    DELTA_MS, QUOTE_EXTRA = d, D3
    return replay(("SNDK", "s8", "s8", S8_T0, S8_T1, f"-check{d:.0f}"))


if __name__ == "__main__":
    main(sys.argv[1:])
