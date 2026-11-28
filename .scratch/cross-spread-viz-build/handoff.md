# 执行图交接：跨所价差回归可视化（xviz）

地图：[map.md](map.md)

## 前沿

- [01: 共享回测核心、报价层缓存与中枢预热](issues/01-shared-core-cache-warmup.md)（无阻塞，可立即开始）

## 依赖拓扑

`01 → 02 → {03 → 05, 04 → 06} → 07`

## 依据文档

- 开发规格：[`docs/strategies/cross-spread-viz-spec.md`](../../docs/strategies/cross-spread-viz-spec.md)
- 架构 ADR：[`docs/adr/0001-cross-spread-viz-architecture.md`](../../docs/adr/0001-cross-spread-viz-architecture.md)
- 规划图：[`../cross-spread-viz/map.md`](../cross-spread-viz/map.md)
- 交互原型脚本（变体 B）：[`../cross-spread-viz/assets/06-gen-prototype.py`](../cross-spread-viz/assets/06-gen-prototype.py)

## 状态总览

- 已完成：暂无（执行地图新建于 2026-11-28）。
- 约束提醒：严格保持第一阶段只读边界、前端零派生计算、`scripts/check.sh` 绿灯与 `GLOSSARY.md` 术语口径。
