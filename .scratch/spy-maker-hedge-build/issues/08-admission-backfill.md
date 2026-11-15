# 08: 合约准入补证（research）

**What to build:** 补齐[决定合约准入证据与未知项处理](../spy-maker-hedge/issues/10-decide-contract-admission.md)列出的必要 UNKNOWN。只查官方规则、SDK 或合约单位公式，不用字段猜测替代语义。

- 双方经济乘数、PnL 数量口径、最终结算币。
- 公司行动（股息、拆股）怎样进入价格、数量或现金流。
- RH 交易日历、停牌、盘外 oracle 与价格带；Arcus 休市锚点与价格带。
- 资金费 raw 编码、字段单位与计费周期（两所分别）。
- USD 换算来源：USDG ≠ USD 时的取价方向、规模与时点。

**Blocked by:** 无

**Status:** todo

- [ ] 每项写明「证明了什么、没证明什么」及官方来源与访问时点
- [ ] 仍为 UNKNOWN 的显式标注，不含推测
- [ ] 结论可直接供 07（回放门）与 10（沙盒门）判断准入
- [ ] 产出写入 `assets/`，票内只放链接与摘要

## 实现备注
