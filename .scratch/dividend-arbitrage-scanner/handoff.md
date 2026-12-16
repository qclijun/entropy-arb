# EWY 型分红套利扫描器交接

## 前沿

当前前沿为 [04 · 分档可匹配容量、往返现金流与压力情景](issues/04-capacity-cashflows.md)，todo，ready-for-agent，无阻塞（02、03 已完成）；其后 05（入口/告警/门禁/回放），伞票 01 待全部子票完成后关闭。集成分支 `feat/dividend-arbitrage-scanner` @ ee637d3（913 测试全绿）。2026-12-16 已将审核结论整理为[正式规格](../../docs/strategies/dividend-arbitrage-scanner-spec.md)，用户确认以统一只读扫描入口验收实时与回放。基线 d16d1ce，本阶段仅发布文档，未实施或部署。已核对模板、状态、链接和收益算例，历史证据见本地审核报告 `.scratch/dividend-scanner-review/assets/review.md`。下一步先实现待定事件日历与双腿预录，随后按 T01–T11 验收。EWY 缺同期币安深度及 HL 结算预言机原值，仅作时序与算术样例。后续独立验证记录放本图 assets。
