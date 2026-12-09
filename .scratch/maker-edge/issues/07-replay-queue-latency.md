# 回放器：队列模型 + 延迟注入 + 六项 markout 拆解

Type: task
Status: open
Blocked by: 01, 05

## Question

先评估 `hftbacktest`（能否吃 arcus/lighter 的 L2 增量和 speed bump 规则、队列模型怎么选），再决定改用它还是扩展 `entropy_arb/maker/tick_replay.py`，给出理由。成交按队列位置（保守的 FIFO 位置估计 + 撤单比例假设）、按 04 实测的延迟分布注入，arcus 的 taker speed bump 和撤单优先按 01 原文建模。输出：每笔成交在 100ms/1s/5s/30s 的 markout，拆成价差、逆选、费与返佣、资金费、库存、跨所调拨六项。回放器先用 12 的实盘逐笔对账来校准；对账不过时先修回放器，不改策略。

## Answer
