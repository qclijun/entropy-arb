# 向 Ondo 确认限频、挂单与计分规则

Type: task
Label: wayfinder:task
Status: open
Assignee:
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 

## Question

向 Ondo 支持（或用已有账户的只读接口/沙盒）确认以下几项，并记录答复原文与来源：①Perps 下单/撤单限频（Public Beta 页写默认 1 次/秒，Spot 指南写 30 次/秒、与 Spot 共享），能否申请提额；②每个账户的最大挂单数；③Perps 最小单量和最小名义额；④挂单保证金按挂单价还是 mark 计算；⑤post-only 单与自己的挂单交叉时如何处理。另据[核实流动性池计分细节与合规边界](02-verify-lp-scoring.md)，一并确认：⑥高频按 mid 重挂、刻意不挂最优价是否违反 spoofing/layering 条款；⑦买卖两侧是否各分该市场一半预算；⑧子账户单独计分还是与主账户合并；⑨k 的取值，以及 85/10/5 分档与距离衰减怎样组合。

## Context

来自[核实 Ondo Perps 交易 API 与保证金规则](01-verify-ondo-trading-api.md)的 UNKNOWN。如果限频是 1 次/秒，一次双边重挂（撤 2 + 挂 2）约需 4 秒，会直接约束挂单规则。HITL：需要用户联系支持或授权使用沙盒，本票不在主网下单。

## Comments
