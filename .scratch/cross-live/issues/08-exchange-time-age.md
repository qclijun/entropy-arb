# 08: 采集器按交易所时间计盘口 age，跨腿时间对齐

**What to build:** `tools/xcollect.py` 三个 feed（`entropy_arb/cross/venues.py`）的 `age_ms` 一律按交易所时间：每条 socket 维护「已收到的最新交易所时间戳」作为 socket 时钟（同一 socket 帧有序，故该 socket 上所有盘口至少确认到此刻），`age = 采样时刻 − socket 时钟`；无交易所时间戳时退回收帧时间。来源：arcus `contents.timestamp`（µs）、HL `l2Book` `data.time`（ms）、lighter 帧 `timestamp`（ms）。修正 00558f6 按单市场最后变动时间计 age 会误杀安静市场的问题。跨腿对齐：`age` 改为交易所时间后，盘口时间 = `ts − age`，两腿都满足 `age ≤ max_age_ms` 即两腿时间差 ≤ `max_age_ms`；默认 `max_age_ms` 由 5000 降到 1000。

**Blocked by:** None (can start immediately)

**Blocks:** 03, 07（门槛与纸面都依赖可信的采集数据）

**Status:** done

- [x] 三个 feed 的 age 按 socket 交易所时钟计算，单测覆盖：积压（帧到得及时但时间戳旧 → age 大）、安静市场（同 socket 其他市场推进时钟 → age 小）、无时间戳退回收帧时间
- [x] `store.py` 文档写清 `age_ms` 定义；`sim.Params.max_age_ms` 默认 1000，xviz 护栏 / 缓存键随之生效
- [x] `scripts/check.sh` 通过；两采集器重启后 age 分布合理（lighter / HL / arcus 各自 p50、p99） —— arcus 改一市场一 socket 后达标，见下
- [x] 记录：修复前数据无交易所时间，无法事后校正

## Comments

- 背景：map Notes「arcus 盘口两采集器不一致」「根因」；entropy-collect 同类缺陷（连接级新鲜度、含 ping/pong）但一市场一 socket，晚间验证见 `assets/collect_lag_20261201.txt`。

## Implementation Notes

- `entropy_arb/cross/venues.py`：新增 `SocketClock`（socket 上最新交易所时间，无时间戳退回最后收帧时间，旧时间戳不回退）；HL 用 fast socket 的 `data.time`、lighter 用帧顶层 `timestamp`、arcus 用 `contents.timestamp`，三者 `snapshot()` 的 age 均为 `now − socket 时钟`。取代 00558f6 的单市场时间戳与 lighter 的“任何帧到达”时钟。
- `sim.Params.max_age_ms` 5000 → 1000；`xviz/health.py` 的 `MAX_AGE_MS` 改为引用它；`store.py` 文档与 `docs/strategies/cross-spread-viz-spec.md` 同步。
- 测试：`tests/test_cross.py` 新增 socket 时钟（积压 / 无时间戳 / 不回退）与 arcus 安静市场、HL 时间戳解析；`scripts/check.sh` 618 passed, 1 skipped，mypy 44 files 无错。
- 重启后 2 分钟（12-01 ~13:00）age 分布：10s 采集器 arcus p50 1275 / p90 4951 / p99 7660ms（58% > 1s），lighter p50 49ms，lighter-rh 94ms，hl-io/xyz ~470ms；1s 采集器 arcus p50 377 / p90 1253ms（14.7% > 1s，单市场 socket 安静时会虚高），lighter 57ms。同进程 lighter/HL 正常 → 积压在 arcus 连接本身，与进程无关，且午间也存在。
- 附带发现：`tools/forward_replay.py` 用 10s 采集器数据补 entropy-collect 缺口；三组 SNDK 各只用 1 分钟，其余 8 组 14–19% 分钟来自 xbooks。
- 晚间对照定修法（`assets/arcus_lag_20261201.txt`、`assets/arcus_lag_20261202_split.txt`，后者 12-02 00:01 起按 33→8→3→1 顺序各 150s，单次、时段与 socket 数有混杂）：arcus 33 市场共 1 socket 晚间 ANT 帧 lag p50 1.3–12.7s、每相位都有 keepalive 断线；nLevels 20→10 无改善；每 socket 8 个 p50 1356 / p90 13812ms 断 3 次（22:10 那轮 4 socket 时尚可，波动大），3 个 p50 497 / p90 1228 断 2 次，1 个 p50 510 / p90 1113ms、0 断线、帧率 129/s 收全，与同时单市场对照 socket（p50 277 / p90 928）接近。根因（代理路径还是服务端按连接限速）未定，只确认分 socket 有效，故 `ArcusFeed.PER_SOCKET` 100 → 1（lighter 不变）。lighter / HL 单市场 socket 晚间正常（`assets/collect_lag_20261201.txt`），无需改动。
- 结果（`entropy-xcollect` 12-02 00:14:15 重启；同进程前后对比）：10s 采集器 arcus 全市场 age 00:00–00:14 p50 7399 / p90 22542 / p99 32535ms、>1s 79% → 00:15–00:23 p50 634 / p90 1522 / p99 11539、>1s 27%。验收口径改为「与 1s 采集器单市场 socket 同秒一致」：ANT 同秒 10s 版 p50 586 / p90 1288 / >1s 29% vs 1s 版 620 / 1287 / 22%（重启前 7382 / 22167 / 79% vs 623 / 1668 / 29%，同秒 age 差 >500ms 81% → 20%），即两采集器不再分歧。剩余 >1s 是 arcus 单市场 socket 本身的水平（安静市场无帧推进时钟 + 网络），归 `11`；p99 偏高另含重连后快照的旧时间戳。单市场 socket 仍偶发 keepalive 断线（00:19、00:20 各 1 次，1s 重连）。
- 风险：arcus 连接数 = 市场数（现 33 + 1s 采集器 1）；`xcollect` 重新发现市场时一次重开全部 feed、无错峰，arcus 连接上限未知，若出现拒连再加错峰。
- 变异证明：`entropy_arb/cross/venues.py` `ArcusFeed.PER_SOCKET` 1 → 100，`tests/test_cross.py::test_arcus_gets_one_socket_per_market` 失败 `[['ANT-USD', 'QNT-USD']] == [['ANT-USD'], ['QNT-USD']]`；还原后通过。`scripts/check.sh` 622 passed、mypy 通过。
