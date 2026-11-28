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

## Not yet specified

- 采集健康页的具体指标口径（覆盖率、断档、age_ms 分布怎么算、阈值多少），等页面原型定了再看。
- 规格的整合：各票结论如何汇成一份 spec 与 ADR、交给哪张开发地图。
- 日后接交易时的接缝细节（下单入口放哪、与 live/maker 进程的关系）：本地图只保证不排除，细节等交易 effort。

## Out of scope

- 下单 / 交易功能：用户 2026-11-28 定为第一阶段之后的另一个 effort。
