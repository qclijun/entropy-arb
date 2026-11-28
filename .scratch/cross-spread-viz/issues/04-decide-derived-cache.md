# 决定派生数据缓存方案

Type: grilling
Label: wayfinder:grilling
Status: resolved
Assignee: agent
Parent: [规划跨所价差回归的可视化界面](../map.md)
Blocked by: 01, 03

## Question

界面所需的中间价价差、可成交价差、中枢、进出场记录：每次请求从原始 CSV 现算，还是按回归配对 × 日预算并缓存？若缓存：格式、位置、失效条件（参数变化、当日文件仍在追加）、与 xbacktest 是否共用。

## Answer

2026-11-28 与用户经 grilling 定下。格式实测见 [`../assets/04-cache-format.md`](../assets/04-cache-format.md)。按 domain-modeling 的标准不另写 ADR：缓存随时可以删掉重建，以后要换方案也容易。

- **只缓存报价层**：每个市场每天存一份 `ts → (买一, 卖一, 卖出均价, 买入均价)`，即 `sim.quote` 的输出。价差、中枢、偏离、进出场记录都不缓存，每次用 `sim` 现算：全历史 `spreads + simulate` 不到 0.07 s，耗时的 `load_quotes` 约占九成（票 01）。中枢是在各天报价拼接之后滚动计算的，所以不存在跨日问题，结果和不走缓存时逐项相同。
- **和 xbacktest 共用**：缓存逻辑放进迁到 `entropy_arb/cross/` 的 `load_quotes`（ADR 0001），界面和 `tools/xbacktest.py` 用同一个缓存目录。
- **当天不缓存**：当天还在追加的明文 `.csv` 每次现算；只有被 `compress_past` 压成 `.csv.gz` 的天才写缓存。当天的增量读取留给票 05。
- **失效**：缓存键 = `market`、`day`、`notional`、`max_age_ms`、源 `.csv.gz` 的大小和 mtime，再加上 `store.decode`、`sim.vwap`、`sim.quote` 三个函数源码的哈希。任何一项变了，旧缓存就不再命中，不需要手动维护版本号。
- **格式**：parquet，snappy 压缩（pyarrow 默认的压缩算法和级别），每个市场每天一个文件。列为 `t:int64, bid, ask, sell, buy:float64`，缓存键写进文件元数据。没选原始二进制和 `.npy`，原因是 parquet 自带 schema 和元数据，duckdb、pandas 能直接查。各格式的读取速度差不多，因为耗时主要在构造 dict。没选 zstd，是用户的决定：采用 pyarrow 默认值。
- **位置与写入**：`logs/xcache/quotes/<day>/<market>.<key>.parquet`；先写临时文件再 rename；第一次读到时才写，不做定时预热。
- **清理**：缓存不设上限，也不自动清理，随时可以删掉重建；以后磁盘真成了问题再加 `--prune`。`logs/xviz/runs/` 下的重跑结果全部保留，手动删除，和报价缓存分开放，不合并。
- **中枢预热**：看一段日期时，自动多读起始日之前 `window` 秒的报价，让中枢从第一个点就有值。界面和 `xbacktest` 都做预热，默认打开，这样两边结果一致。
- 开发地图要做的事：`requirements.txt` 加 pyarrow；按上面的键写好缓存命中、失效和当天不缓存的测试；`xbacktest` 加上预热之后，结果会和旧版本有出入，提交时要说明。
