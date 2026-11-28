# 交接：跨所价差回归可视化

地图：[map.md](map.md)

## 前沿

01–08 全部调研、架构、原型与口径工单已于 2026-11-28 结案，当前仅剩最后收尾一步：
- 将 `map.md`、`docs/adr/0001-cross-spread-viz-architecture.md` 与 01–08 全部结论整合为最终开发规格 `docs/strategies/cross-spread-viz-spec.md`，并准备交给开发地图。

已完成：01 测量、02 调研、03 架构（[ADR 0001](../../docs/adr/0001-cross-spread-viz-architecture.md)）、04 缓存（报价层 parquet+snappy，界面与 xbacktest 共用并默认中枢预热）、05 近实时通路（不改 xcollect，纯只读增量 tail CSV + SSE + 抽取 sim.py 增量中枢）、06 页面原型（选定变体 B：三栏量化终端 + 偏离归零三联图 + 顶栏内联参数条）、07 防过拟合约束（强制样本内标注与默认对照、冻结单与 72h 样本外前向检验、禁跨回归配对寻优与多档取优、资金费/小样本/`ex-best` 提示、后端 `lag >= 1` 参数硬护栏）、08 采集健康指标（双覆盖率口径、`>30s` 采集器断档与 `≥3 拍` 断流、`age_ms>=0` 四分位、绿黄红阈值、今日内存增量+近 1 小时视图+历史日 `logs/xcache/health/` 缓存）。
