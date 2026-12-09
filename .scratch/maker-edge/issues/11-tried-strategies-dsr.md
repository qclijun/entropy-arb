# 已试策略与参数组合清单 + Deflated Sharpe / PBO

Type: task
Status: open
Blocked by: 无

## Question

从 git 历史和 `.scratch/*/assets` 汇总全部试过的策略与参数组合（跨所回归的多个配对和入场档、SNDK 前向、Ondo LP 的 E5/S8/d3/d4 与 5 个市场 × 5 个时段、SPY 挂单对冲、xlive ANT、异常偏离），记录试验次数 N 与各组合的日收益序列，算 Deflated Sharpe 和 PBO（CSCV）。如果之后任何候选的样本内 Sharpe 在扣掉这个 N 之后不显著，就不能作为 go 的证据。

## Answer
