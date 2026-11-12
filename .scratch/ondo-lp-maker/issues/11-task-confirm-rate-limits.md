# 向 Ondo 确认限频、挂单与计分规则

Type: task
Label: wayfinder:task
Status: resolved
Assignee: qclijun（HITL：用户发送询问）
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 

## Question

向 Ondo 支持（或用已有账户的只读接口/沙盒）确认以下几项，并记录答复原文与来源：①Perps 下单/撤单限频（Public Beta 页写默认 1 次/秒，Spot 指南写 30 次/秒、与 Spot 共享），能否申请提额；②每个账户的最大挂单数；③Perps 最小单量和最小名义额；④挂单保证金按挂单价还是 mark 计算；⑤post-only 单与自己的挂单交叉时如何处理。另据[核实流动性池计分细节与合规边界](02-verify-lp-scoring.md)，一并确认：⑥高频按 mid 重挂、刻意不挂最优价是否违反 spoofing/layering 条款；⑦买卖两侧是否各分该市场一半预算；⑧子账户单独计分还是与主账户合并；⑨k 的取值，以及 85/10/5 分档与距离衰减怎样组合。

## Context

来自[核实 Ondo Perps 交易 API 与保证金规则](01-verify-ondo-trading-api.md)的 UNKNOWN。如果限频是 1 次/秒，一次双边重挂（撤 2 + 挂 2）约需 4 秒，会直接约束挂单规则。HITL：需要用户联系支持或授权使用沙盒，本票不在主网下单。

## Comments

- 2026-11-09 起草询问稿（下方英文），由用户通过 Ondo 支持渠道发出；收到答复后把原文和来源贴在本票。除原 ⑨ 项外，补问了周末定价切换时刻和 impact 价数量参数（API 研究 #31、#34），因为工单 06 的挂单规则依赖这两点。

（2026-11-12 起由下方精简稿取代，原 11 问稿见 git 历史）

```text
Subject: Liquidity rewards — is this quoting pattern compliant?

Hi Ondo Perps team,

We have a verified non-US account and plan to provide passive liquidity on
Perps (starting with SNDK-USD.P) for the USDC Rewards liquidity pool, via the
REST API with post-only orders, from a single account.

We plan to keep one order per side within 0-5 bps of mid, typically one tick or
more behind the best bid/ask, and re-quote when mid moves (minimum resting time
of several seconds). Is this consistent with your spoofing/layering rules? Is
there a minimum resting time or a re-quote frequency you consider abusive?

Thank you!
```
- 2026-11-12 用户决定，其余问题不再询问，询问稿精简为只问合规（上方）：
  - ① **限频**：不问。限频调度按文档默认 30 次/秒配置，遇 HTTP 429 退避并记录，按实际触发情况再调。
  - ③ **最小单量**：按名义额 $10，数量按 `baseIncrement` 0.001 取整。
  - ⑦ **买卖两侧各分该市场一半预算**：按此假设。库存到持仓上限、只挂一侧时，该市场奖励最多减半。
  - ②④⑤⑧ 与本策略无关，不问：每市场只挂 2 张单；保证金占用 ≤ 40%；买价永远低于卖价；只用一个账户。
  - ⑨ **k**：由工单 10 用 k 网格校准。
  - ⑩ **周末切换时刻**：按时刻表（周五/周日 20:00 ET），03 与 13 的数据吻合。
  - ⑪ **impact 数量**：按 `/v1/markets` 的 `impactPriceQuoteSize`（当前 1000）。
  - 本票保持 open，只等 ⑥ 合规答复（HITL：用户发送）。答复前按 06 规则 9 只做小额实盘；10 的扩量条件 3 也等它。
- 2026-11-13 用户转述 Ondo 支持答复：上述挂单方式（每侧一张 post-only、mid 0–5 bps、通常比最优价差一档以上、随 mid 重挂、最短驻留数秒）不违反 spoofing/layering 规则。答复原文与来源尚未贴入，收到后补在本条下。

## Answer

Ondo 确认合规（⑥）：按 06 的挂单规则做，不构成 spoofing/layering，无需改规则。06 规则 9 的门槛解除，10 的扩量条件 3 满足。其余各问按 2026-11-12 用户决定落定（见上），不再等答复：限频按 30 次/秒配置、以 HTTP 429 为准；最小名义额 $10、数量按 0.001 取整。10 扩量条件 4（"11 已确认限频与最小单量"）据此视为满足，实盘中出现 429 或最小单量被拒时按 08 处理并回到本票。
