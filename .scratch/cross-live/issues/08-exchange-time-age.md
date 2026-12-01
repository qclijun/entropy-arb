# 08: 采集器按交易所时间计盘口 age，跨腿时间对齐

**What to build:** `tools/xcollect.py` 三个 feed（`entropy_arb/cross/venues.py`）的 `age_ms` 一律按交易所时间：每条 socket 维护「已收到的最新交易所时间戳」作为 socket 时钟（同一 socket 帧有序，故该 socket 上所有盘口至少确认到此刻），`age = 采样时刻 − socket 时钟`；无交易所时间戳时退回收帧时间。来源：arcus `contents.timestamp`（µs）、HL `l2Book` `data.time`（ms）、lighter 帧 `timestamp`（ms）。修正 00558f6 按单市场最后变动时间计 age 会误杀安静市场的问题。跨腿对齐：`age` 改为交易所时间后，盘口时间 = `ts − age`，两腿都满足 `age ≤ max_age_ms` 即两腿时间差 ≤ `max_age_ms`；默认 `max_age_ms` 由 5000 降到 1000。

**Blocked by:** None (can start immediately)

**Blocks:** 03, 07（门槛与纸面都依赖可信的采集数据）

**Status:** claimed

- [x] 三个 feed 的 age 按 socket 交易所时钟计算，单测覆盖：积压（帧到得及时但时间戳旧 → age 大）、安静市场（同 socket 其他市场推进时钟 → age 小）、无时间戳退回收帧时间
- [x] `store.py` 文档写清 `age_ms` 定义；`sim.Params.max_age_ms` 默认 1000，xviz 护栏 / 缓存键随之生效
- [ ] `scripts/check.sh` 通过；两采集器重启后 age 分布合理（lighter / HL / arcus 各自 p50、p99） —— 部分：lighter / HL 正常；10s 采集器 arcus 不合理（p50 1.3s，58% > 1s），待晚间对照定修法
- [x] 记录：修复前数据无交易所时间，无法事后校正

## Comments

- 背景：map Notes「arcus 盘口两采集器不一致」「根因」；entropy-collect 同类缺陷（连接级新鲜度、含 ping/pong）但一市场一 socket，晚间验证见 `assets/collect_lag_20261201.txt`。

## Implementation Notes

- `entropy_arb/cross/venues.py`：新增 `SocketClock`（socket 上最新交易所时间，无时间戳退回最后收帧时间，旧时间戳不回退）；HL 用 fast socket 的 `data.time`、lighter 用帧顶层 `timestamp`、arcus 用 `contents.timestamp`，三者 `snapshot()` 的 age 均为 `now − socket 时钟`。取代 00558f6 的单市场时间戳与 lighter 的“任何帧到达”时钟。
- `sim.Params.max_age_ms` 5000 → 1000；`xviz/health.py` 的 `MAX_AGE_MS` 改为引用它；`store.py` 文档与 `docs/strategies/cross-spread-viz-spec.md` 同步。
- 测试：`tests/test_cross.py` 新增 socket 时钟（积压 / 无时间戳 / 不回退）与 arcus 安静市场、HL 时间戳解析；`scripts/check.sh` 618 passed, 1 skipped，mypy 44 files 无错。
- 重启后 2 分钟（12-01 ~13:00）age 分布：10s 采集器 arcus p50 1275 / p90 4951 / p99 7660ms（58% > 1s），lighter p50 49ms，lighter-rh 94ms，hl-io/xyz ~470ms；1s 采集器 arcus p50 377 / p90 1253ms（14.7% > 1s，单市场 socket 安静时会虚高），lighter 57ms。同进程 lighter/HL 正常 → 积压在 arcus 连接本身，与进程无关，且午间也存在。
- 附带发现：`tools/forward_replay.py` 用 10s 采集器数据补 entropy-collect 缺口；三组 SNDK 各只用 1 分钟，其余 8 组 14–19% 分钟来自 xbooks。
- 剩余：晚间对照（`assets/arcus_lag_20261201.txt`、`assets/collect_lag_20261201.txt`）决定 arcus 分 socket 还是改路由。
