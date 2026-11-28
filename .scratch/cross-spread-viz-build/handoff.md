# 执行图交接：跨所价差回归可视化（xviz）

地图：[map.md](map.md)

## 前沿

- [03: 单配对交互调参、参数硬护栏与子进程全量重跑队列](issues/03-tuning-guardrails-rerun-queue.md)（`02` 已完成，可立即开始）
- [04: 近实时增量 Tail 通路、今日内存热区与 SSE 10s 监控](issues/04-realtime-tail-hotzone-sse.md)（与 `03` 并行）

## 依赖拓扑

`01(done) → 02(done) → {03 → 05, 04 → 06} → 07`

## 依据文档

- 开发规格：[`docs/strategies/cross-spread-viz-spec.md`](../../docs/strategies/cross-spread-viz-spec.md)
- 架构 ADR：[`docs/adr/0001-cross-spread-viz-architecture.md`](../../docs/adr/0001-cross-spread-viz-architecture.md)
- 规划图：[`../cross-spread-viz/map.md`](../cross-spread-viz/map.md)
- 交互原型脚本（变体 B）：[`../cross-spread-viz/assets/06-gen-prototype.py`](../cross-spread-viz/assets/06-gen-prototype.py)

## 状态总览

- 已完成：`01`（共享 `RollingCenter`、Parquet + snappy 报价缓存、`backtest.py` 共用入口、`tools/xbacktest.py --out` 与默认预热、`scripts/check.sh` 纳入 `cross` 核心 `mypy`）；`02`（`tools/xviz.py` 服务、变体 B 研究台、uPlot 三联图、`/api/runs`、`/api/pair`；见票内实现记录）。
- 本机注意：`127.0.0.1:8765` 当前被原型 `http.server`（`-d .scratch/cross-spread-viz/assets`）占用，起 xviz 前先停它或用 `--port`。
- 约束提醒：严格保持第一阶段只读边界、前端零派生计算、`scripts/check.sh` 绿灯与 `GLOSSARY.md` 术语口径。
