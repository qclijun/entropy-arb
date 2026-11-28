# 交接：跨所价差回归可视化

地图：[map.md](map.md)

## 前沿

规划阶段已于 2026-11-28 全部完成，交付物均已入库：
- 架构 ADR：[`docs/adr/0001-cross-spread-viz-architecture.md`](../../docs/adr/0001-cross-spread-viz-architecture.md)
- 完整开发规格：[`docs/strategies/cross-spread-viz-spec.md`](../../docs/strategies/cross-spread-viz-spec.md)
- 交互原型脚本：[`assets/06-gen-prototype.py`](assets/06-gen-prototype.py)

下一步：基于上述规格与 ADR 新建执行地图（如 `.scratch/cross-spread-viz-build/`）推进编码与测试实现。

已完成：01 测量、02 调研、03 架构（ADR 0001）、04 缓存（报价层 parquet+snappy，界面与 xbacktest 共用并默认中枢预热）、05 近实时通路（不改 xcollect，纯只读增量 tail CSV + SSE + 抽取 sim.py 增量中枢）、06 页面原型（选定变体 B：三栏量化终端 + 偏离归零三联图 + 顶栏内联参数条）、07 防过拟合约束（强制样本内标注与默认对照、冻结单与 72h 样本外前向检验、禁跨回归配对寻优与多档取优、资金费/小样本/`ex-best` 提示、后端 `lag >= 1` 参数硬护栏）、08 采集健康指标（双覆盖率口径、`>30s` 采集器断档与 `≥3 拍` 断流、`age_ms>=0` 四分位、绿黄红阈值、今日内存增量+近 1 小时视图+历史日 `logs/xcache/health/` 缓存）、规格汇编（`docs/strategies/cross-spread-viz-spec.md`）。
