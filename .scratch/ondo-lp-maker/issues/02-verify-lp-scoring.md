# 核实流动性池计分细节与合规边界

Type: research
Label: wayfinder:research
Status: resolved
Assignee: qclijun (research agent: ondo_scoring)
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 

## Question

流动性池计分还有哪些可核实的细节：k 是否公开或能从公开信息推断；快照频率与随机方式；分数和份额按账户还是按地址计；双边与单边是否同权；高频按 mid 重挂、挂单刻意不在最优价，是否会落入 spoofing/layering 或其他扣回条款；合格市场与预算按什么规则每周变化；历史各周结果是否公开可查（可用于校准份额）。

## Context

规则来源见起点文档的「活动规则要点」。k 未知是审核最大问题：策略挂在 3–5 bps，若 k 大，分数会远低于按带内同分的估算。

## Comments

- 研究分支 `research/ondo-scoring-2026-11-08`，提交 https://github.com/qclijun/entropy-arb/commit/26caee33c131831f91251d1464498e2d1061dc11

## Resolution

详见 [../research/lp-scoring.md](../research/lp-scoring.md)。

- k 未公开，公开数据也无法反推。85/10/5 分带与 e^(−kd) 怎样组合同样未说明；距离按盘口 mid 计。
- 快照约每分钟一次、间隔随机，周末照常，每次覆盖全部合格市场；随机方式未公开。单边可得分，bid/ask 独立计分，但两侧预算怎么分未知。
- 奖励按交易账户发放。子账户是否单独计分未知；ToS 禁止用多账户套奖励，违者可追回已发奖励。
- spoofing/layering 没有定义，也没有量化阈值，按 mid 重挂、刻意挂次优价是否合规全凭官方裁量。API 默认限频 1 req/s。
- 合格市场每周开始时公布，W1 与 W2 是同一组 20 个市场。公开 schedule API 已排出 W3 预算 125K/125K/30K，W3 市场未知。周度流动性池结果和份额不公开，只能看自有账户历史。
