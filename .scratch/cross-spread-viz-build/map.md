# 实现跨所价差回归可视化界面（xviz）

Label: wayfinder:map

## Destination

按[规划图](../cross-spread-viz/map.md)锁定的 [ADR 0001](../../docs/adr/0001-cross-spread-viz-architecture.md) 与开发规格 [`docs/strategies/cross-spread-viz-spec.md`](../../docs/strategies/cross-spread-viz-spec.md)，实现跨所价差回归可视化本机 Web 服务（`aiohttp.web` + 免构建静态前端 + 本地托管 uPlot 1.6.32），覆盖回测结果浏览、近实时监控、采集健康、交互调参及冻结前向检验四类用途，并通过 `scripts/check.sh` 与端到端只读边界验收。

## Notes

- 本图是执行图，票产出代码、测试与验收记录，不重新讨论架构与规格。决策变更一律回[规划图](../cross-spread-viz/map.md)与 [`docs/strategies/cross-spread-viz-spec.md`](../../docs/strategies/cross-spread-viz-spec.md)。
- 术语严格遵循 [`GLOSSARY.md`](../../GLOSSARY.md)「跨所价差回归」一节：**回归配对**、**中枢**、**偏离**（避免混称跨所配对、场所配对、均值、基准价差、信号）。
- 布局与交互细节参照已选定原型脚本 [`../cross-spread-viz/assets/06-gen-prototype.py`](../cross-spread-viz/assets/06-gen-prototype.py)（变体 B：三栏量化终端 + 偏离归零三联图 + 顶栏内联参数条）。
- **第一阶段只读红线**：没有任何下单、写交易所或读取私钥的路径；不改动 `tools/xcollect.py`、不写 `logs/xbooks/`、不控制 `entropy-xcollect.service` 或任何 systemd 服务；仅监听 `127.0.0.1:8765`，无登录、不绑 tailscale/公网。
- **规则单一来源与前端铁律**：共用计算留在 `entropy_arb/cross/`，CLI 与界面共用同一份规则；**前端不计算任何派生数**（价差、中枢、偏离、阈值带、成本、盈亏、健康率全由 Python 算好下发）。
- **每票工作纪律**：每次会话至多完成一张票；尽可能采用 TDD；新增/迁入 Python 模块均纳入 `scripts/check.sh` 的 `mypy` 范围；每票完成后跑单测与 `scripts/check.sh`，走 `code-review`，将产出与验证记录写入对应工单后再提交。

## Tickets

拓扑顺序：`01 → 02 → {03 → 05, 04 → 06} → 07`

| 编号 | 工单 | 阻塞于 | 状态 |
| --- | --- | --- | --- |
| 01 | [共享回测核心、报价层缓存与中枢预热](issues/01-shared-core-cache-warmup.md) | 无 | done |
| 02 | [贯穿路径：Web 服务壳、变体 B 终端与 uPlot 三联图回测浏览](issues/02-web-tracer-uplot-backtest.md) | 01 | done |
| 03 | [单配对交互调参、参数硬护栏与子进程全量重跑队列](issues/03-tuning-guardrails-rerun-queue.md) | 02 | done |
| 04 | [近实时增量 Tail 通路、今日内存热区与 SSE 10s 监控](issues/04-realtime-tail-hotzone-sse.md) | 02 | done |
| 05 | [冻结参数与样本外前向检验闭环](issues/05-freeze-forward-testing.md) | 03 | done |
| 06 | [采集健康独立视图、双覆盖率口径与历史摘要缓存](issues/06-collection-health-view.md) | 04 | done |
| 07 | [Systemd 常驻部署、只读边界审计与端到端验收](issues/07-systemd-readonly-audit-e2e.md) | 03, 04, 05, 06 | todo |

## Decisions so far

<!-- 本图记录执行结果，不放决策；已关闭票的产出与验证摘要写进对应票内，这里只追加一行链接与产出摘要。 -->
- [01](issues/01-shared-core-cache-warmup.md)：抽取 `RollingCenter`、`quotes.py`（Parquet + snappy 报价缓存与预热）及 `backtest.py` 共享核心，`tools/xbacktest.py` 补齐 `--out`/`stderr` 进度并默认开启预热（`2026-11-27` 实测 `2/286` 对在 `15bp` 档差异）；`scripts/check.sh` 575 passed + 35 files mypy 零报错。

## Out of scope

- 实盘下单、交易路由、资金费模型及与 `live` / `maker` 进程的联动（留待后续独立的交易 effort 与新 ADR）。
- 跨回归配对自动参数寻优、单配对网格搜索、历史留出切分。
- 修改 `tools/xcollect.py` 或把采集方式改成 socket 推送。
- 外部技术栈（Grafana、纯静态报告、FastAPI、NiceGUI、Streamlit、Panel、LWC、ECharts、Plotly）。
