# 向 Ondo 确认限频、挂单与计分规则

Type: task
Label: wayfinder:task
Status: open
Assignee: qclijun（HITL：用户发送询问）
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 

## Question

向 Ondo 支持（或用已有账户的只读接口/沙盒）确认以下几项，并记录答复原文与来源：①Perps 下单/撤单限频（Public Beta 页写默认 1 次/秒，Spot 指南写 30 次/秒、与 Spot 共享），能否申请提额；②每个账户的最大挂单数；③Perps 最小单量和最小名义额；④挂单保证金按挂单价还是 mark 计算；⑤post-only 单与自己的挂单交叉时如何处理。另据[核实流动性池计分细节与合规边界](02-verify-lp-scoring.md)，一并确认：⑥高频按 mid 重挂、刻意不挂最优价是否违反 spoofing/layering 条款；⑦买卖两侧是否各分该市场一半预算；⑧子账户单独计分还是与主账户合并；⑨k 的取值，以及 85/10/5 分档与距离衰减怎样组合。

## Context

来自[核实 Ondo Perps 交易 API 与保证金规则](01-verify-ondo-trading-api.md)的 UNKNOWN。如果限频是 1 次/秒，一次双边重挂（撤 2 + 挂 2）约需 4 秒，会直接约束挂单规则。HITL：需要用户联系支持或授权使用沙盒，本票不在主网下单。

## Comments

- 2026-11-09 起草询问稿（下方英文），由用户通过 Ondo 支持渠道发出；收到答复后把原文和来源贴在本票。除原 ⑨ 项外，补问了周末定价切换时刻和 impact 价数量参数（API 研究 #31、#34），因为工单 06 的挂单规则依赖这两点。

```text
Subject: API trading questions — Perps liquidity rewards (market making)

Hi Ondo Perps team,

We have a verified non-US account and plan to provide passive liquidity on
Perps (starting with SNDK-USD.P) for the USDC Rewards liquidity pool, quoting
via the REST API with post-only orders. Before going live we'd like to confirm
the following so we stay within limits and the program rules:

Rate limits & orders
1. Perps order/cancel rate limit: the Public Beta page says 1 request/second
   by default, while the Spot API guide says 30 actions/s (burst 60), shared
   between Spot and Perps. Which applies to Perps today? Can it be raised for
   market makers, and how do we apply?
2. Maximum number of open orders per account (and per market)?
3. Perps minimum order size and minimum notional per market?
4. Is the margin reserved for a resting order computed at the order's limit
   price or at the mark price?
5. If a post-only order would cross one of our own resting orders, is it
   rejected (post_only_has_match), or handled by self-trade prevention?

Rewards & compliance
6. We plan to keep one order per side within 0-5 bps of mid, typically one tick or
   more behind the best bid/ask, and re-quote when mid moves (minimum resting
   time of several seconds). Is this consistent with your spoofing/layering
   rules? Is there a minimum resting time or a re-quote frequency you
   consider abusive?
7. Are bid and ask scored as separate pools (each with half of the market's
   budget) or combined into one score?
8. Is a sub-account scored separately or combined with its main account? We
   intend to use a single account only.
9. What value of k is used in e^(-k x distance), and how does it combine with
   the 85/10/5 band split (separate pools per band, or one global score)?

Weekend pricing
10. At what exact times (with timezone) does the oracle switch from the
    external feed to the internal weekend oracle and back?
11. Is the impact price used by the weekend oracle computed with the
    `impactPriceQuoteSize` returned by /v1/markets (currently 1000 USDC)?

Thank you!
```
