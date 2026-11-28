# 执行图交接：跨所价差回归可视化（xviz）

地图：[map.md](map.md)

## 前沿

- 无：`01`–`07` 全部完成。剩下的人工步骤：停掉占用 8765 的原型 `http.server`，再按 `deploy/systemd/entropy-xviz.service` 头部注释安装启用。

## 依赖拓扑

`01(done) → 02(done) → {03(done) → 05(done), 04(done) → 06(done)} → 07(done)`

## 依据文档

- 开发规格：[`docs/strategies/cross-spread-viz-spec.md`](../../docs/strategies/cross-spread-viz-spec.md)
- 架构 ADR：[`docs/adr/0001-cross-spread-viz-architecture.md`](../../docs/adr/0001-cross-spread-viz-architecture.md)
- 规划图：[`../cross-spread-viz/map.md`](../cross-spread-viz/map.md)
- 交互原型脚本（变体 B）：[`../cross-spread-viz/assets/06-gen-prototype.py`](../cross-spread-viz/assets/06-gen-prototype.py)

## 状态总览

- 已完成：`01`（共享 `RollingCenter`、Parquet + snappy 报价缓存、`backtest.py` 共用入口、`tools/xbacktest.py --out` 与默认预热、`scripts/check.sh` 纳入 `cross` 核心 `mypy`）；`02`（`tools/xviz.py` 服务、变体 B 研究台、uPlot 三联图、`/api/runs`、`/api/pair`；见票内实现记录）；`03`（`guard.py` 参数护栏、单配对试算与对照、`reruns.py` 子进程重跑 + `/api/events` SSE、重跑队列视图）；`04`（`live.py` tail + 热区 + 中枢逐比特一致、`/api/live`、SSE `live` 事件、近实时列表/两腿盘口/停滞红条）；`05`（`freezes.py` 只增不改冻结单 + `.superseded.json` 标记、服务端 `freeze_ts`、前向现算与 72h 进度、`前向检验` 页）；`06`（`health.py` 双覆盖率/断档/断流/分位数、今日挂 tail、历史日扫描 + JSON 缓存、`采集健康` 页）；`07`（`entropy-xviz.service`、只读边界审计测试、SSE 固定 30 s 心跳、真实数据端到端验收记录在票内）。
- 本机注意：`127.0.0.1:8765` 当前被原型 `http.server`（`-d .scratch/cross-spread-viz/assets`）占用，起 xviz 前先停它或用 `--port`。
- 约束提醒：严格保持第一阶段只读边界、前端零派生计算、`scripts/check.sh` 绿灯与 `GLOSSARY.md` 术语口径。
