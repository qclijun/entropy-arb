# 参数冻结 + 样本外前向 SPRT + 账本对账 → go/no-go

Type: HITL
Status: open
Blocked by: 11, 12

## Question

参数冻结后提交 commit，样本外前向按 02 的 SPRT 判定，并设最长观察期。盈亏以交易所账本加链上 USDC 净值变化（扣出入金）为准，与本地账本逐笔核对；净收益扣掉借贷基准和机房成本后与 $12/天比较。写最终 go/no-go。

## Answer
