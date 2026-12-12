# 回放器：队列模型 + 延迟注入 + 六项 markout 拆解

Type: task
Status: open
Blocked by: 01, 05

## Question

先评估 `hftbacktest`（能否吃 arcus/lighter 的 L2 增量和 speed bump 规则、队列模型怎么选），再决定改用它还是扩展 `entropy_arb/maker/tick_replay.py`，给出理由。成交按队列位置（保守的 FIFO 位置估计 + 撤单比例假设）、按 04 实测的延迟分布注入，arcus 的 taker speed bump 和撤单优先按 01 原文建模。输出：每笔成交在 100ms/1s/5s/30s 的 markout，拆成价差、逆选、费与返佣、资金费、库存、跨所调拨六项。回放器先用 12 的实盘逐笔对账来校准；对账不过时先修回放器，不改策略。

## Comments

- 2026-12-09 选型与 v1：[`assets/07/engine-decision-20261209.md`](../assets/07/engine-decision-20261209.md)。不用 hftbacktest（要新增 31 个包、策略须用 numba 写）；不扩展 tick_replay（没有队列模型）。自写 `arcus_l2.py` 与 `l2sim.py`（两档队列假设、引擎时间轴上的延迟注入、价差/逆选/费用 markout）。还缺：资金费、库存、对冲腿（放到 08）；按 VPS 延迟分布抽样；用 12 的实盘对账校准。
- 2026-12-12 进展：①快照覆盖可靠性落地（深度外 top 不再输出错误盘口，05 的 6 条 mismatch 在复验中归零、代价是 ANT 6.5% BBO 计无法核对）；②`Sim` 支持按 kind 的延迟采样，缺省固定延迟行为不变，含由 04/05 实测分位拟合的 lognormal 采样器；③VPS 同步数据单组回放冒烟跑通（输出丢弃、不计 trial）。详见 [`assets/07/replay-upgrade-20261212.md`](../assets/07/replay-upgrade-20261212.md)。仍未做：用 12 实盘逐笔校准，本票保持 open。

## Answer
