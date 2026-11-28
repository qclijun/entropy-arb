# 交接：跨所价差回归可视化

地图：[map.md](map.md)

## 前沿

- [决定近实时监控的数据通路](issues/05-decide-realtime-path.md)（grilling，已解锁）
- [页面与交互原型](issues/06-prototype-pages.md)（prototype，已解锁）
- [决定调参界面的防过拟合约束](issues/07-decide-tuning-overfit-guard.md)（grilling，未阻塞）

已完成：01 测量、02 调研、03 架构（2026-11-28，[ADR 0001](../../docs/adr/0001-cross-spread-viz-architecture.md)）、04 缓存（2026-11-28，报价层 parquet+snappy，界面与 xbacktest 共用并默认中枢预热）。每个会话最多一张非研究票；05 须遵守 ADR 0001 的只读边界与「前端不算派生数」，并承接当天未缓存文件的增量读取设计。
