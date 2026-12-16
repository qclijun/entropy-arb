# EWY 型分红套利扫描器交接

## 前沿

当前前沿为 [05 · 统一只读入口、告警、独立禁开输出与回放一致](issues/05-entry-alerts-gate-replay.md)，todo，ready-for-agent，无阻塞（02–04 已完成）；05 完成后伞票 01 关闭并做整体 code-review。集成分支 `feat/dividend-arbitrage-scanner` @ 00a4506（944 测试全绿）。2026-12-16 已将审核结论整理为[正式规格](../../docs/strategies/dividend-arbitrage-scanner-spec.md)，用户确认以统一只读扫描入口验收实时与回放。基线 d16d1ce，本阶段仅发布文档，未实施或部署。已核对模板、状态、链接和收益算例，历史证据见本地审核报告 `.scratch/dividend-scanner-review/assets/review.md`。下一步先实现待定事件日历与双腿预录，随后按 T01–T11 验收。EWY 缺同期币安深度及 HL 结算预言机原值，仅作时序与算术样例。后续独立验证记录放本图 assets。
