# Ondo LP Maker 实现与验证

## Notes

- 交易规则以 `docs/strategies/ondo-lp-maker-spec.md` 为准；执行工单在 `issues/`，当前交接见 `handoff.md`。
- 本目录早期缺少 map，18 号票收口时补上；历史实现细节仍在各票正文，不回填成逐票摘要。

## Decisions so far

- [18：多日前向回放复筛与 go/no-go](issues/18-multi-day-forward-rescreen.md)：85/85 格完成；仅 XAG RTH 通过冻结门槛，GO 仅限下一张跨所硬护栏 + 小仓位 switchback 设计票，不直接扩量或工作日上线。报告在 `assets/forward-multi-day-2026-12-11/report.md`。

## Not yet specified

- XAG RTH 的跨所硬护栏参数、switchback 样本与停止条件；18 不替下一票预先决定。

## Out of scope

- 直接扩量、工作日上线、通用 SessionCalendar，以及对 DRAM 取整规则的策略修改。
