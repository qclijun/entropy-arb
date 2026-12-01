# 09: entropy-collect 晚间时延验证与新鲜度口径

**What to build:** `entropy-collect`（SNDK 前向检验数据源，也是实盘引擎 `entropy_arb/feeds.py` 的同一套 feed）的新鲜度是连接级的：任何帧（含 ping/pong）到达即刷新 `alive_ts`，不记交易所时间，看不见投递积压。一市场一 socket，午间实测（12-01 12:46）io/xyz:SNDK p50 ~290ms、lighter / RH p50 ~60ms，均正常。用 22:22 / 23:52 的晚间探测（`assets/collect_lag_20261201.txt`）判定晚高峰是否积压：
- 若无积压（p99 < 1s）：记录结论，SNDK 前向检验数据可用，关票。
- 若有积压：`feeds.py` 的新鲜度改按交易所时间（HL `data.time`、lighter `timestamp`，同 08 的 socket 时钟），`recorder.py` 只在两腿交易所时间都新鲜时计样本；评估对 SNDK 前向检验结论的影响。注意 `feeds.py` 也被实盘引擎用于下单前的陈旧判断，改动须保住现有测试与 `staleness_sec` 语义。

**Blocked by:** None（等晚间探测结果）

**Status:** done

- [x] 晚间探测结果记入本票，给出「有 / 无积压」结论
- [x] （不适用：无积压）有积压时：feed 新鲜度按交易所时间，单测覆盖；`scripts/check.sh` 通过；说明对前向检验的影响

## 结果（2026-12-02）

晚间探测（`assets/collect_lag_20261201.txt`，`assets/collect_lag_test.py`，单市场 socket，每轮 300s，lag = 到达时间 − 帧内交易所时间）：

| 市场 | 22:27 p50 / p99 / max (ms) | 23:57 p50 / p99 / max (ms) |
|---|---|---|
| io:SNDK | 325 / 716 / 1162 | 312 / 771 / 865 |
| xyz:SNDK | 329 / 685 / 1023 | 329 / 778 / 1242 |
| lighter SNDK | 81 / 376 / 547 | 58 / 638 / 1385 |
| lighter-rh SNDK | 68 / 353 / 750 | 72 / 495 / 1273 |

结论：**无积压**（四个市场两轮 p99 均 < 1s；同时段 10s 采集器 arcus 共用 socket 积压到十几秒，见 08，问题只在 arcus 多市场 socket）。entropy-collect 一市场一 socket，晚高峰投递正常，SNDK 前向检验数据可用，`feeds.py` 不改。注意：探测是独立 socket，不是 entropy-collect 进程本身；连接级 `alive_ts` 看不见积压这一缺陷仍在，若以后改成多市场共用 socket 需重新评估。
