# 05 VPS 录制验收（2026-12-10，部分日）

## 实现

- VPS 服务：`entropy-tickrec-ant.service`，直连、只读、user systemd + linger。
- 录制标的：ANT、NVDA、SNDK。
- Lighter：`order_book` 增量、`trade`；新增 `lighter.l2gaps.csv` 记录 nonce 断档。
- Arcus：`l2OrderbookUpdates` 100 档、`bbo`、`trades`、`oraclePrices`；断档写 `arcus.l2gaps.csv` 并请求 REST 快照桥接。
- 验收工具：`tools/validate_tickrec.py`。

## 当前数据验收

数据目录：`logs/ticks-ant/2026-12-10/`（UTC，尚未录满 24 小时）。

| 标的 | Arcus L2 deltas | Arcus gap events | missing seq | gap rate | bbo checked | bbo match | Lighter gaps |
|---|---:|---:|---:|---:|---:|---:|---:|
| ANT-USD | 1,203,526 | 3 | 107 | 0.0089% | 116,542 | **100%** | 0 |
| NVDA-USD | 32,597 | 1 | 1 | 0.0031% | 6,814 | **100%** | 0 |
| SNDK-USD | 29,450 | 1 | 146 | 0.4933% | 8,477 | **100%** | 0 |

说明：SNDK 的 146 个缺失序列发生在刚开始订阅的一次断档附近；当前 bbo 可核对帧仍全部一致。需录满一天后确认断档率是否回落。

## 资源

- 当前总数据约 45 MB（部分日）。
- 服务内存约 45 MB RSS，CPU 约 9%。
- 50 GB 根盘部署后可用约 45 GB。
- 按当前增长速度，三所合计约 1.5–2 GB/天，预计可录 3 周左右。

## 结论

- **bbo 一致性 ≥99.9%：当前通过（三所均 100%）。**
- **序号断档率：已能量化；SNDK 初始断档需观察。**
- **流量/磁盘：已量化。**
- 状态：实现完成，验收待录满 24 小时后复跑。
