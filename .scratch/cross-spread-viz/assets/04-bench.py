"""Compare cache formats for one market's quotes: raw array('d'), numpy .npy, parquet (none/snappy/zstd).

Measures file size, write time, read->columns time, read->dict[int, tuple] time (what sim needs today).
"""
import array, os, pickle, sys, time, tempfile
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

data = pickle.load(open(sys.argv[1], "rb"))
tmp = tempfile.mkdtemp()
N = 20


def best(fn):
    ts = []
    for _ in range(N):
        t = time.perf_counter(); r = fn(); ts.append(time.perf_counter() - t)
    return min(ts) * 1e3, r


def to_dict_cols(t, bid, ask, sell, buy):
    return dict(zip(t, zip(bid, ask, sell, buy)))


for name, q in data.items():
    rows = sorted(q.items())
    cols = [[r[0] for r in rows]] + [[r[1][i] for r in rows] for i in range(4)]
    print(f"\n== {name}: {len(rows)} rows")
    res = []

    # raw array('d'), row-major, 5 doubles/row
    path = os.path.join(tmp, f"{name}.bin")
    def w_raw():
        a = array.array("d")
        for ts, v in rows: a.extend((ts,) + v)
        with open(path, "wb") as f: a.tofile(f)
    def r_raw_cols():
        a = array.array("d")
        with open(path, "rb") as f: a.fromfile(f, os.path.getsize(path) // 8)
        return a
    def r_raw_dict():
        b = r_raw_cols()
        return {int(b[i]): (b[i+1], b[i+2], b[i+3], b[i+4]) for i in range(0, len(b), 5)}
    res.append(("raw array('d')", path, w_raw, r_raw_cols, r_raw_dict))

    # numpy .npy, structured columns (int64 ts + 4 float64)
    npath = os.path.join(tmp, f"{name}.npy")
    dt = np.dtype([("t", "<i8"), ("bid", "<f8"), ("ask", "<f8"), ("sell", "<f8"), ("buy", "<f8")])
    def w_np():
        arr = np.empty(len(rows), dt)
        for k, c in zip(dt.names, cols): arr[k] = c
        np.save(npath, arr)
    def r_np_cols():
        return np.load(npath)
    def r_np_dict():
        a = np.load(npath)
        return to_dict_cols(a["t"].tolist(), a["bid"].tolist(), a["ask"].tolist(), a["sell"].tolist(), a["buy"].tolist())
    res.append(("numpy .npy", npath, w_np, r_np_cols, r_np_dict))

    for comp in ("none", "snappy", "zstd"):
        ppath = os.path.join(tmp, f"{name}.{comp}.parquet")
        def w_pq(ppath=ppath, comp=comp):
            tbl = pa.table({"t": pa.array(cols[0], pa.int64()), "bid": cols[1], "ask": cols[2], "sell": cols[3], "buy": cols[4]},
                           metadata={"notional": "2000", "max_age_ms": "5000"})
            pq.write_table(tbl, ppath, compression=comp)
        def r_pq_cols(ppath=ppath):
            return pq.read_table(ppath)
        def r_pq_dict(ppath=ppath):
            t = pq.read_table(ppath)
            return to_dict_cols(*(t.column(c).to_pylist() for c in ("t", "bid", "ask", "sell", "buy")))
        res.append((f"parquet {comp}", ppath, w_pq, r_pq_cols, r_pq_dict))

    print(f"{'format':<16}{'bytes':>10}{'write ms':>10}{'read cols ms':>14}{'read dict ms':>14}  equal")
    for label, p, w, rc, rd in res:
        wms, _ = best(w)
        cms, _ = best(rc)
        dms, d = best(rd)
        print(f"{label:<16}{os.path.getsize(p):>10}{wms:>10.2f}{cms:>14.2f}{dms:>14.2f}  {d == q}")
