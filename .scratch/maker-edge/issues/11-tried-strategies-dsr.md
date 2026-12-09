# 已试策略与参数组合清单 + Deflated Sharpe / PBO

Type: task
Status: done
Blocked by: 无

## Question

从 git 历史和 `.scratch/*/assets` 汇总全部试过的策略与参数组合（跨所回归的多个配对和入场档、SNDK 前向、Ondo LP 的 E5/S8/d3/d4 与 5 个市场 × 5 个时段、SPY 挂单对冲、xlive ANT、异常偏离），记录试验次数 N 与各组合的日收益序列，算 Deflated Sharpe 和 PBO（CSCV）。如果之后任何候选的样本内 Sharpe 在扣掉这个 N 之后不显著，就不能作为 go 的证据。

## Answer

证据：[`assets/11/report-20261209.md`](../assets/11/report-20261209.md)，脚本 `assets/11/dsr.py`（带自检）。

- 已试组合约 4,590 个（F2 跨所价差回归的筛选占绝大多数），按冻结口径取 **N_trials = 5,000**。
- F1 冻结前向策略：日 SR 0.858，N=5,000 时 DSR = 0.405 < 0.95 → 现在不能作为 go 的证据；如果矩不变，需要 32 个覆盖日（还差约 14 天，预计 12-23 前后）。
- PBO 留到 08/09 有参数网格时再算。
- 未检查：扫描器实际扫过的标的数、F2 11 月回测的配对数。
