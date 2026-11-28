# 交接：跨所价差回归可视化

地图：[map.md](map.md)

## 前沿

- [决定调参界面的防过拟合约束](issues/07-decide-tuning-overfit-guard.md)（grilling，未阻塞）

已完成：01 测量、02 调研、03 架构（2026-11-28，[ADR 0001](../../docs/adr/0001-cross-spread-viz-architecture.md)）、04 缓存（2026-11-28，报价层 parquet+snappy，界面与 xbacktest 共用并默认中枢预热）、05 近实时通路（2026-11-28，不改 xcollect，纯只读增量 tail CSV + SSE + 抽取 sim.py 增量中枢）、06 页面原型（2026-11-28，选定变体 B：三栏量化终端 + 偏离归零三联图 + 顶栏内联参数条）。每个会话最多一张非研究票；07 须遵守 ADR 0001 的只读边界与「前端不算派生数」，完成后继续收口采集健康指标口径并整合为最终 `docs/strategies/cross-spread-viz-spec.md`。
