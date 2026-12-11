"""Reproduce DRAM no_valid_price on the first 2026-12-07 after-hours book."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
FORWARD = ROOT / ".scratch/ondo-lp-maker-build/assets/forward-2026-12-08"
sys.path[:0] = [str(ROOT), str(FORWARD)]
import forward as F  # noqa: E402
from entropy_arb.maker.strategy import _side  # noqa: E402
from entropy_arb.maker.tick_replay import load_ondo_raw  # noqa: E402
from entropy_arb.maker.venue import MarketMeta  # noqa: E402

cfg, _ = F.config("DRAM")
t0, t1 = F.SESSIONS["2026-12-07"]["after"]
books, _ = load_ondo_raw(ROOT / "logs/ticks-candidates/2026-12-07/ondo.raw.tsv.gz",
                         market="DRAM-USD.P", t_min=t0, t_max=t1)
book = next(b for b in books if b[1] and b[2]
            and abs(max(b[1]) - 39.52) < 1e-9 and abs(min(b[2]) - 39.53) < 1e-9)
bids, asks = book[1], book[2]
mid = (max(bids) + min(asks)) / 2
rows = []
meta = MarketMeta(cfg["sim"]["qty_step"], cfg["sim"]["min_notional_usd"], cfg["sim"]["price_tick"])
for buy, same in ((True, bids), (False, asks)):
    sign = -1 if buy else 1
    touch = max(same) if buy else min(same)
    target = meta.round_px(mid * (1 + sign * cfg["quote"]["d_target_bps"] / 1e4), up=not buy)
    behind_touch = touch + sign * meta.price_tick
    candidate = round(min(target, behind_touch) if buy else max(target, behind_touch), 10)
    alternate = meta.round_px(behind_touch, up=not buy)
    distance = sign * (candidate - mid) / mid * 1e4
    alternate_distance = sign * (alternate - mid) / mid * 1e4
    quote, reason = _side(buy, same, mid, meta, cfg["quote"], 0.0, None, t0, mid)
    assert quote is None and reason == "no_valid_price"
    assert distance > cfg["quote"]["d_cap_bps"]
    assert 0 < alternate_distance <= cfg["quote"]["d_cap_bps"]
    rows.append({"side": "buy" if buy else "sell", "mid": mid, "touch": touch,
                 "target_rounded": target, "behind_touch": alternate, "candidate": candidate,
                 "candidate_distance_bps": distance, "behind_touch_distance_bps": alternate_distance,
                 "d_cap_bps": cfg["quote"]["d_cap_bps"], "reason": reason})
print(json.dumps(rows, indent=2))
