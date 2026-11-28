import sys, pickle
sys.path.insert(0, "tools"); sys.path.insert(0, ".")
from pathlib import Path
import xbacktest
from entropy_arb.cross import sim, store
root = Path("logs/xbooks"); p = sim.Params()
out = {}
out["MU_all"] = xbacktest.load_quotes(root, store.days(root), "arcus.MU", p)
out["MU_day"] = xbacktest.load_quotes(root, ["2026-11-27"], "arcus.MU", p)
pickle.dump(out, open(sys.argv[1], "wb"))
