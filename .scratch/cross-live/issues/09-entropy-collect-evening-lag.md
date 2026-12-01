# 09: entropy-collect 晚间时延验证与新鲜度口径

**What to build:** `entropy-collect`（SNDK 前向检验数据源，也是实盘引擎 `entropy_arb/feeds.py` 的同一套 feed）的新鲜度是连接级的：任何帧（含 ping/pong）到达即刷新 `alive_ts`，不记交易所时间，看不见投递积压。一市场一 socket，午间实测（12-01 12:46）io/xyz:SNDK p50 ~290ms、lighter / RH p50 ~60ms，均正常。用 22:22 / 23:52 的晚间探测（`assets/collect_lag_20261201.txt`）判定晚高峰是否积压：
- 若无积压（p99 < 1s）：记录结论，SNDK 前向检验数据可用，关票。
- 若有积压：`feeds.py` 的新鲜度改按交易所时间（HL `data.time`、lighter `timestamp`，同 08 的 socket 时钟），`recorder.py` 只在两腿交易所时间都新鲜时计样本；评估对 SNDK 前向检验结论的影响。注意 `feeds.py` 也被实盘引擎用于下单前的陈旧判断，改动须保住现有测试与 `staleness_sec` 语义。

**Blocked by:** None（等晚间探测结果）

**Status:** todo

- [ ] 晚间探测结果记入本票，给出「有 / 无积压」结论
- [ ] 有积压时：feed 新鲜度按交易所时间，单测覆盖；`scripts/check.sh` 通过；说明对前向检验的影响
