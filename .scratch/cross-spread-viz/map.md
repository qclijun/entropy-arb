# 规划跨所价差回归的可视化界面

Label: wayfinder:map

## Destination

锁定架构与技术选型（一份 ADR），并写成可交给开发地图的页面 / 数据流规格（`docs/strategies/cross-spread-viz-spec.md`）。覆盖四类用途：回测结果浏览、近实时监控、采集健康、交互调参。本地图不写界面代码。

## Notes

- 数据与规则：`tools/xcollect.py` 写入 `logs/xbooks/<UTC日>/`（格式见 `entropy_arb/cross/store.py`），`tools/xbacktest.py` + `entropy_arb/cross/sim.py` 是回测；规则以 `docs/strategies/cross-spread-reversion-backtest.md` 为准。
- 术语以 `GLOSSARY.md`「跨所价差回归」一节为准：回归配对、中枢、偏离。回归配对 ≠ Entropy-Anchored Pair。
- 已由用户确认（2026-11-28）：
  - 四类用途全要：(a) 回测结果浏览（排行 → 单配对时间序列 + 进出场标记）、(b) 近实时监控、(c) 采集健康、(d) 交互调参（含改参数重跑）。
  - 单用户，本机 localhost，远程走 SSH 隧道，无登录。
  - 第一阶段只读：只读 `logs/xbooks` 与回测结果，不下单、不碰 live/maker 进程、不控制 `entropy-xcollect.service`。支持交易是以后的另一个 effort。
  - 硬约束：后端是本仓库内的 Python，直接调用 `entropy_arb.cross.sim`，界面、回测、日后交易共用同一套规则；纯静态报告、Grafana 等外部栈不选。
- 每次会话调用 `grilling` 与 `domain-modeling`；外部事实用 `research`；页面问题用 `prototype`。
- 证据放 `assets/`（`.scratch/**` 被 gitignore，入库需 `git add -f`）。每个会话最多解决一张非研究票。

## Decisions so far

<!-- 一行一张已关闭票：摘要 + 链接；答案只存票内 -->

- [测量现有数据规模与回测耗时](issues/01-measure-data-and-backtest-cost.md)：单配对全历史现算约 0.6 s（九成耗在 `store.decode`），全量回测 545 配对 `--jobs 8` 墙钟 24.5 s、单进程 ≤143 MiB；解压后 4.4 GB / 1660 万行，每条序列全历史中位 2.3 万点、最多 7.8 万点；当前约 207 个市场，每日新增 gz 约 60–90 MB（估算）。
- [调研图表库与应用框架](issues/02-survey-chart-libs-and-frameworks.md)：uPlot 最快最小、自带联动但无标记 API；ECharts 联动/标记/降采样齐全但折线不能增量追加；lightweight-charts 有标记与追加、需署名 TradingView；Plotly 体积大且受 WebGL 上下文数限制。Streamlit 无推送、整页重跑；NiceGUI 基于 FastAPI 带 WS 与进程任务助手；FastAPI + 免构建前端最灵活、长任务自理。Pool 在 `tools/xbacktest.py`，Python 3.14 默认 forkserver。
- [决定应用架构与技术栈](issues/03-decide-app-architecture.md)：aiohttp.web + 免构建前端 + 仅 uPlot；规则搬进 `entropy_arb/cross/` 由 CLI 与界面共用，前端不算派生数；单配对详情进程内现算、全量重跑子进程跑 `xbacktest --out`；`entropy_arb/xviz/`，systemd user service 只绑 `127.0.0.1:8765`。见 [ADR 0001](../../docs/adr/0001-cross-spread-viz-architecture.md)（注：`.venv` 实为 Python 3.12）。
- [决定派生数据缓存方案](issues/04-decide-derived-cache.md)：只缓存报价层（每个市场每天一份），放在共用的 `load_quotes` 里，界面和 xbacktest 共用；价差、中枢、进出场记录现算。当天文件不缓存；缓存键含参数、源文件和源码哈希。格式为 parquet + snappy，放在 `logs/xcache/quotes/`，不自动清理。界面和 xbacktest 都默认多读 `window` 秒做中枢预热。
- [决定近实时监控的数据通路](issues/05-decide-realtime-path.md)：不改 `xcollect`，`xviz` 纯只读按 `(inode, 字节偏移量)` 增量 tail 当日 `.csv`（`+1 s` 扫盘、`+3 s` 补扫、残行跳过）+ SSE 推送（每 30 s 心跳）；把 `sim.py` 滑动中位数抽成可增量状态机实现实时与回测共用；内存热区保留今日全天加昨日预热窗口，总览只算瞬时偏离、不维护虚拟持仓，冷启动先绑定端口后台加载。
- [页面与交互原型](issues/06-prototype-pages.md)：审阅 A/B/C 三变体后选定**变体 B（三栏量化终端 + 偏离归零三联图）**；左导轨分 `研究台` / `采集健康` / `重跑队列`，`研究台` 内 Master-Detail 零跳转，右栏顶部内联参数条调参，三联图含绝对价差与可成交双轨、偏离归零视图（`mid - 中枢` + 对称阈值带 + 按 revert/stop/time/open 区分标记）、回合盈亏柱与累计 PnL。
- [决定调参界面的防过拟合约束](issues/07-decide-tuning-overfit-guard.md)：所有回测与调参常驻「样本内」且改参对照默认值；禁跨回归配对自动寻优与多档取优排序；新增不可改删的 `logs/xviz/freezes/` 冻结单与变体 B 第 4 导轨 `前向检验`（72h 参考线，按需现算）；常驻「不含资金费」并按持仓 ≥60m / `time` 出场强提示，附小样本与 `ex-best` 指标及后端 `lag >= 1` 等参数硬护栏。
- [决定采集健康页的指标口径与告警阈值](issues/08-decide-health-metrics.md)：覆盖率拆「采集在线率」与「新鲜盘口率」并单列深度不足；断档取 `Δts > 30 s`（滤 20 s 单拍抖动），断流取有效写盘期连续 `≥ 3 拍` 无效；`age_ms >= 0` 算 p50/p95/p99/max；绿/黄/红默认阈值写死后端；今日由 tail 协程增量维护并支持切「最近 1 小时」，历史日摘要缓存到 `logs/xcache/health/<day>.json`。
- **规格定稿（2026-11-28）**：已将 ADR 0001 与工单 01–08 全部结论整合为开发规格 [`docs/strategies/cross-spread-viz-spec.md`](../../docs/strategies/cross-spread-viz-spec.md)，可移交执行地图开展实现。

## Not yet specified

- 日后接交易时的接缝细节（下单入口放哪、与 live/maker 进程的关系）：本地图只保证不排除，细节等交易 effort。

## Out of scope

- 下单 / 交易功能：用户 2026-11-28 定为第一阶段之后的另一个 effort。
