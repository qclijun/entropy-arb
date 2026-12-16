# EWY 型分红套利扫描器交接

## 前沿

无前沿：[01](issues/01-dividend-arbitrage-scanner.md) 伞票及子票 02–05 全部 done。集成分支 `feat/dividend-arbitrage-scanner` @ c0cf993（1025 测试全绿）。下一步是独立事件验证（冻结参数后用同步双腿盘口核对覆盖/告警/成本），不是继续开发；实盘 feed 接入与常驻部署在 spec Out of Scope 内，需要时新开票。2026-12-16 已将审核结论整理为[正式规格](../../docs/strategies/dividend-arbitrage-scanner-spec.md)，用户确认以统一只读扫描入口验收实时与回放。基线 d16d1ce，本阶段仅发布文档，未实施或部署。已核对模板、状态、链接和收益算例，历史证据见本地审核报告 `.scratch/dividend-scanner-review/assets/review.md`。下一步先实现待定事件日历与双腿预录，随后按 T01–T11 验收。EWY 缺同期币安深度及 HL 结算预言机原值，仅作时序与算术样例。后续独立验证记录放本图 assets。
