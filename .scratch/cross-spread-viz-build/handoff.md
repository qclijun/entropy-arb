# 执行图交接：跨所价差回归可视化（xviz）

地图：[map.md](map.md)

## 前沿

- [02: 贯穿路径：Web 服务壳、变体 B 终端与 uPlot 三联图回测浏览](issues/02-web-tracer-uplot-backtest.md)（`01` 已完成，可立即开始）

## 依赖拓扑

`01(done) → 02 → {03 → 05, 04 → 06} → 07`

## 依据文档

- 开发规格：[`docs/strategies/cross-spread-viz-spec.md`](../../docs/strategies/cross-spread-viz-spec.md)
- 架构 ADR：[`docs/adr/0001-cross-spread-viz-architecture.md`](../../docs/adr/0001-cross-spread-viz-architecture.md)
- 规划图：[`../cross-spread-viz/map.md`](../cross-spread-viz/map.md)
- 交互原型脚本（变体 B）：[`../cross-spread-viz/assets/06-gen-prototype.py`](../cross-spread-viz/assets/06-gen-prototype.py)

## 状态总览

- 已完成：`01`（共享 `RollingCenter`、Parquet + snappy 报价缓存、`backtest.py` 共用入口、`tools/xbacktest.py --out` 与默认预热、`scripts/check.sh` 纳入 `cross` 核心 `mypy`）。
- 约束提醒：严格保持第一阶段只读边界、前端零派生计算、`scripts/check.sh` 绿灯与 `GLOSSARY.md` 术语口径。
