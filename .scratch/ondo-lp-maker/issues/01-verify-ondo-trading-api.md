# 核实 Ondo Perps 交易 API 与保证金规则

Type: research
Label: wayfinder:research
Status: resolved
Assignee: qclijun (research agent: ondo_api)
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 

## Question

Ondo Perps 能否程序化交易？需官方来源核实：认证方式、下单/撤单/改单接口、post-only 语义与拒单行为、订单与成交推送（WS/REST）及断线补发、限频、价格/数量精度与最小单量、挂单是否占用保证金及计算方式、强平规则、周末交易时段与休市定价机制。未公开项标 UNKNOWN，不估造。

## Context

起点文档 `docs/strategies/ondo-lp-maker-weekend.md` 只用了公开只读接口 `/v1/perps/{depth,trades,volume,open_interest}`。账户已就绪，但本票不连账户、不下单。

## Comments

- 研究分支：`research/ondo-api-2026-11-08`；提交 [`e5b017c`](https://github.com/qclijun/entropy-arb/commit/e5b017c8dc3865730e208850a364a6e33362e58b)。未开 PR、未合并。研究代理受 worktree 隔离限制未能回写本票，由主会话代为记录。

## Resolution

可程序化交易：API Key（HMAC）走 REST 下单/撤单，post-only 遇撮合直接返回 400 `post_only_has_match`；WS 推送私有订单和成交，另有死人开关和沙盒。没有改单接口，重挂要先撤再下。WS 断线不补发、无序列号，只能用 REST 拉成交并按 id 去重。

挂单占用保证金，每个市场取 max(买侧, 卖侧)。全仓模式，强平时先撤全部挂单再分批平仓，收 1.5% 强平费；SNDK 5x 杠杆，维持保证金率 10%。交易 24/7：周末用内部 oracle，按 impact 价做 EMA（τ=1h），mark 每次更新最多变 50 bps，且限制在 ±1/max_leverage 区间内。我方挂单可能推动周末 oracle。

阻碍决策的 UNKNOWN：
- 限频说法冲突：Public Beta 页写 1 次/秒，Spot 指南写 30 次/秒。若是 1 次/秒，一次双边重挂约需 4 秒。
- 最大挂单数、Perps 最小单量。
- 挂单保证金按挂单价还是 mark 计算。
- post-only 单与自己的挂单交叉时如何处理。

详见[交易 API 研究资产](../research/ondo-trading-api.md)。
