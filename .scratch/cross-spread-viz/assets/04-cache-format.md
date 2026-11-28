# 04 报价缓存格式实测

票：`../issues/04-decide-derived-cache.md`。测于 2026-11-28。环境：Python 3.12，numpy 2.5.5，pyarrow 26.0.1，装在临时 venv 里，没有装进仓库的 `.venv`。

方法：先用 `04-dump.py` 拿 `.venv` 跑 `xbacktest.load_quotes`，导出 arcus.MU 的报价，再用 `04-bench.py` 对每种格式各跑 20 次，取最快的一次。对照：不走缓存现算 `load_quotes`（全历史，单腿）是 0.347 s。

| 格式 | 全历史 28,380 行：大小 | 写入 | 读成列 | 读成 dict | 单日 8,225 行：大小 | 读成 dict |
|---|---|---|---|---|---|---|
| 原始 `array('d')` | 1,135,200 | 8.21 ms | 0.16 ms | 9.85 ms | 329,000 | 2.62 ms |
| numpy `.npy` | 1,135,392 | 6.06 ms | 0.17 ms | 7.42 ms | 329,192 | 1.73 ms |
| parquet 不压缩 | 1,020,738 | 11.19 ms | 1.78 ms | 11.45 ms | 283,929 | 3.52 ms |
| parquet snappy | 804,038 | 12.44 ms | 2.02 ms | 11.12 ms | 219,422 | 3.79 ms |
| parquet zstd | 635,259 | 14.45 ms | 2.16 ms | 10.71 ms | 173,515 | 5.00 ms |

所有格式读回的结果都和原数据逐项相同。耗时主要花在构造 `sim` 要的 Python dict 上，与格式无关，各格式都比现算快 30–45 倍。

最终选 parquet，snappy 压缩（pyarrow 默认的压缩算法和级别）。理由见票的 Answer 一节。
