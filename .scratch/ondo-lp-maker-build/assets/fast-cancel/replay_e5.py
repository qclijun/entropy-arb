"""E5 tick replay: fast cancel off vs on, plus the live E5 ledger for Sim-to-Real.

    uv run python .scratch/ondo-lp-maker-build/assets/fast-cancel/replay_e5.py

E5 = live run 12-05 21:03:24 CST ($60/$240, commit 138802d) up to the end of the 12-05
tick file (12-06 08:00 CST). Writes one ledger per variant next to this file and prints
the replay report plus latency.py's per-reason cancel table for each, then the live one.
"""
import asyncio
import copy
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from entropy_arb.maker.config import load_maker_config  # noqa: E402
from entropy_arb.maker.ledger import Ledger  # noqa: E402
from entropy_arb.maker.tick_replay import LatencyModel, load_lighter_ticks, load_ondo_raw, run_tick_replay  # noqa: E402

HERE = Path(__file__).resolve().parent
DAY = ROOT / "logs/ticks/2026-12-05"
T0, T1 = 1796475804.5, 1796515195.0
LIVE_DB = ROOT / "live/logs/maker-live.db"


def run(fast: bool):
    cfg, h = load_maker_config(str(ROOT / "live/config-maker.yaml"))
    cfg = copy.deepcopy(cfg)
    cfg["quote"]["size_usd"], cfg["quote"]["pos_cap_usd"] = 60.0, 240.0  # the E5 sizing
    books, trades = load_ondo_raw(DAY / "ondo.raw.tsv.gz")
    ticks = load_lighter_ticks(DAY / "lighter.SNDK.csv")
    path = HERE / f"replay-e5-fast-{'on' if fast else 'off'}.db"
    path.unlink(missing_ok=True)
    ledger = Ledger(str(path))
    rep = asyncio.run(run_tick_replay(f"fast={fast}", cfg, h, books, trades, ticks,
                                      LatencyModel.for_cfg(cfg, urgent_wake=True, fast_cancel=fast),
                                      t_min=T0, t_max=T1, ledger=ledger))
    ledger.close()
    rew = {k: sum(v) / 3600 for k, v in rep.block_rew.items()}  # notional*exp(-k d)*sec, per hour of quoting
    return fast, path, (f"fills {rep.fills}  notional ${rep.ondo_notional:,.0f}  net ${rep.net_pnl:.3f}  "
                        f"cost/$10k ${rep.cost_per_10k:.3f}  places {rep.places}  cancels {rep.cancels}  "
                        f"quoted {rep.quoted_sec / 3600:.2f}h  R(k) score/h "
                        + " ".join(f"k{k}:{v:,.0f}" for k, v in rew.items())
                        + f"  recon_err ${rep.reconcile_err:.4f}  L2+ {rep.risk_l2_plus}  bad {rep.bad_quotes}")


def table(db: Path, since: float, until: float) -> str:
    return subprocess.run([sys.executable, str(HERE / "latency.py"), str(db), "--since", str(since),
                           "--until", str(until)], capture_output=True, text=True, check=True).stdout


if __name__ == "__main__":
    with ProcessPoolExecutor(2) as ex:
        results = sorted(ex.map(run, (False, True)))
    for fast, path, line in results:
        print(f"== replay fast_cancel={fast}\n{line}\n{table(path, 0, 1e18)}")
    print(f"== live E5 ledger\n{table(LIVE_DB, T0, T1)}")
