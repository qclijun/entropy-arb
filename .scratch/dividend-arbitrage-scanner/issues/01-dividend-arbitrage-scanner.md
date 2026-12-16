# 01 · EWY 型跨场所分红套利扫描器

**Status:** done

**Blocked by:** 02, 03, 04, 05（伞票：子票全部完成后关闭）

## 规格

[完整规范与用户故事](../../../docs/strategies/dividend-arbitrage-scanner-spec.md)为本票正文。实施范围、现金流公式、输入输出与 T01–T11 以该文档为准。本票负责记录执行进度及验收证据。

## 交付目标

在大额分配定版前完成观察与录制准备，在最早增仓截止前按方向及规模展示补偿差额、实际可匹配容量和压力净收益。实时与回放共用用户确认的只读入口。独立输出其他策略禁开判断。

## 验收清单

- [x] T01–T04 · 事件版本、未知金额、多源去重、合约准入及录制名单交接。
- [x] T05–T06 · 截止时间、迟到公告、触带、分档深度及失效报价。
- [x] T07–T08 · 特殊补偿只计一次，逐腿资金费、退出价差和压力收益可手工复核。
- [x] T09–T11 · 告警去重、独立门禁、实时与回放一致、缺证据时降级。
- [x] 在本图 assets 中保存运行配置、输入版本、测试结果与未覆盖项。区分历史代理估算与独立事件验证。

## 本地证据（另存）

审核和已知缺口 `.scratch/dividend-scanner-review/assets/review.md` · EWY 代理回放 `.scratch/dividend-scanner-review/assets/results.txt`。该次复核没有同期币安双腿配对所需的完整盘口，不能判定实际成交或收益。

## Answer

2026-12-16 完成并合入集成分支 `feat/dividend-arbitrage-scanner`（c0cf993）。子票链：[02](02-event-rules-admission.md) 事件/规则/准入（T01–T03）、[03](03-leg-clocks-recording.md) 逐腿时钟/截止/录制交接（T04–T05）、[04](04-capacity-cashflows.md) 分档容量/现金流/压力（T06–T08）、[05](05-entry-alerts-gate-replay.md) 统一只读入口/告警/禁开/回放（T09–T11）。整体 code-review（Standards+Spec 双轴）后修复：HL 未声明快档深度只确认 5 档、延迟解锁压力必现（缺失即阻断升级）、补偿按组成逐项过规则、准入/时钟/参考价纳入 received_seq 过滤、变异证明回填至 60 项全红还原。证据与未覆盖项见 `assets/t05-evidence.md`（含运行配置摘要、逐票测试数、变异表）。

未覆盖（诚实口径）：实盘 feed 适配与常驻部署（spec Out of Scope）、独立事件同步盘口验证（EWY 仅时序与算术样例，无同期币安双腿完整盘口）、各来源实际抓取频率/额度与正式告警阈值冻结（map「Not yet specified」）。后续独立验证记录继续放本图 assets。
