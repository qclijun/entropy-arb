import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import xsymbols  # noqa: E402


def row(symbol, a, b, d15, n15, d25, n25):
    return {"symbol": symbol, "a": a, "b": b, "usd_day@15": str(d15), "rounds@15": str(n15),
            "usd_day@25": str(d25), "rounds@25": str(n25)}


def test_rank_noncrypto_skips_crypto_thin_legs_and_few_rounds():
    rows = [
        row("BTC", "hl.BTC", "lighter.BTC", 50, 9, 0, 0),                  # on HL main: crypto
        row("NVDA", "arcus.NVDA", "hl-io.NVDA", 1.8, 1, 0, 0),             # best $ but 1 round
        row("NVDA", "hl-xyz.NVDA", "lighter.NVDA", -2, 9, 1.6, 4),         # 25bp threshold wins
        row("AMD", "hl-xyz.AMD", "lighter.AMD", 10, 18, 3, 5),
        row("THIN", "hl-xyz.THIN", "lighter.THIN", 99, 50, 0, 0),          # thinner leg too small
        row("LOSS", "hl-xyz.LOSS", "lighter.LOSS", -1, 9, -2, 4),
    ]
    vol = {k: 1e6 for r in rows for k in (r["a"], r["b"])} | {"lighter.THIN": 1e3}
    ranked = xsymbols.rank_noncrypto(rows, vol, 5e5, 3)
    assert [(s, x["b"], x["day"], x["rounds"]) for s, x in ranked] == [
        ("AMD", "lighter.AMD", 10.0, 18), ("NVDA", "lighter.NVDA", 1.6, 4)]


def test_top_crypto_drops_stables_and_rwa_before_counting():
    coins = [{"symbol": s, "current_price": p} for s, p in
             [("btc", 6e4), ("usdt", 1.0), ("xaut", 4e3), ("eth", 1.7e3), ("leo", 9.0), ("sol", 71)]]
    assert xsymbols.top_crypto(coins, {"BTC", "ETH", "SOL"}, 3) == (["BTC", "ETH"], ["LEO"])
