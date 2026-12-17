# EWY 型分红套利扫描器交接

## 前沿

当前前沿为 [08 · 发行方 / 公告来源 parser 与独立事件验证](issues/08-sources-parsers-validation.md)，todo，ready-for-agent，阻塞已解（07 完成，集成分支 `feat/dividend-07-evidence-pack` @ fa17eac，1160 passed / 2 skipped）。基线 `dev` 待 PR #3 合并。01–07 全部 done。2026-12-16 已将审核结论整理为[正式规格](../../docs/strategies/dividend-arbitrage-scanner-spec.md)，用户确认以统一只读扫描入口验收实时与回放。基线 d16d1ce，本阶段仅发布文档，未实施或部署。已核对模板、状态、链接和收益算例，历史证据见本地审核报告 `.scratch/dividend-scanner-review/assets/review.md`。下一步先实现待定事件日历与双腿预录，随后按 T01–T11 验收。EWY 缺同期币安深度及 HL 结算预言机原值，仅作时序与算术样例。后续独立验证记录放本图 assets。
