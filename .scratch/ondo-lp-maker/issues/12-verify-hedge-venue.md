# 比较并核实 SNDK 对冲场所候选

Type: research
Label: wayfinder:research
Status: resolved
Assignee: qclijun (research agent: ondo_hedge_venue)
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 

## Question

对 Ondo SNDK 挂单库存，哪个场所最适合作对冲腿？候选：Lighter Core、Lighter RH、tradexyz、entropy（仓库的 `io:SNDK`），以及 Binance、Coinbase（先核实是否上架 SNDK 永续或可交易的代币化股票）。逐项比较：①周末能否成交，按 $5k–$20k 规模的价差与深度；②周末定价机制（oracle、内部撮合或固定锚点），与 Ondo 周末 oracle（impact 价 EMA，τ=1h）的相似程度；③周末与周一美股开盘时相对 Ondo 的基差分布和跳变；④maker/taker 费、资金费、保证金；⑤API 与账户准入，以及仓库里现有的接入代码。不替用户选定，只给出比较结果和证据缺口。

## Context

原策略文档选 Lighter Core 的理由只有"仓库已采集、0 费、中位价差 0.86 bps"，没有和其他场所比较。`record/hedge-markets.json` 中 SNDK 已对接 Lighter Core（id 139）、Lighter RH（id 32）、tradexyz 和 entropy，`docs/go-live-checklist.md` 里的 SNDK 价差策略建议首选 tradexyz。[核实周末对冲条件与周一开盘基差风险](03-verify-weekend-hedge.md)只研究 Lighter Core，作为本票的对比基准。

## Comments

- 用户 2026-11-08 要求建本票并启动研究；entropy 按仓库的 `io:SNDK` 场所理解（用户未明确确认）。
- 2026-11-08 研究完成：分支 `research/ondo-hedge-venue-2026-11-08`，提交 [`a2efdb7`](https://github.com/qclijun/entropy-arb/commit/a2efdb7cdb3cbc1437c9110c39e09a45cea831b2)，未开 PR、未合并。研究代理受 worktree 隔离限制未能回写本票，由主会话代为记录。

## Resolution

六个候选周末都能交易，比较表见[对冲场所研究资产](../research/hedge-venue.md)。

- **Binance SNDKUSDT 永续**最深最便宜：$20k 往返 0.98 bps，±25 bps 深度约 $1.4–1.85M。但它以 USDT 计价，比 Ondo 系统性高约 19 bps，其中约 11 bps 来自 USDT 汇率；官方费率和准入未知。
- **tradexyz**：周末 oracle 与 Ondo 同构（EMA，τ 30min，Ondo 是 1h）。
- **Lighter Core**：0 费，$20k 往返 1.58 bps。
- **entropy**：深度不足约 $30k。
- **Coinbase INTX**：有 SNDK-PERP，但无法取数。

从周末持有到周一开盘的对冲误差：典型 2–12 bps，p90 6–17 bps。1–4 个周末的样本不足以给场所排序。周末资金费都在每个周末 ±2.5 bps 内。

缺口：Coinbase 数据、Binance 费率与准入、RH 周末定价文档、只有一次深度快照、本地分钟数据断档（10-30 周末缺失）、Ondo 资金费与周末切换时刻。
