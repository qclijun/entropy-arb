# 规则原文：撮合、speed bump、费、资金费、预言机、强平、借贷基准

Type: task
Status: done
Blocked by: 无

## Question

逐条摘录一手原文（URL + 读取日期 + 原句），回答：arcus 的撮合优先级、taker speed bump 的机制与是否可测、ALO 与撤单优先、ANT/SPY 等市场的费表与返佣档、资金费公式与结算间隔、预言机来源与更新规则（ANT 有没有可交易标的）、强平规则；lighter 的 Standard/Premium/Plus 账户在挂单、撤单、吃单上的延迟与费用（第三方资料称 Standard 账户吃单、撤单、改单有 300ms 延迟，须用原文核实）、资金费、强平、链上成交里的账户 ID 字段；以及 USDC 借贷基准（Aave/Compound 主网 USDC 供给利率，取 30 日均值）。缺原文的条目标「未证实」。

可证伪点：若 lighter Standard 账户撤单有 ≥ 200ms 延迟，则任何 lighter 挂单方向都排除；若 arcus 费表对 maker 有负费率（返佣），H1 的收益分解要改。

## Answer

证据：[`assets/01-venue-rules.md`](../assets/01-venue-rules.md)，原文快照在 `assets/01-sources/`。

- arcus：ALO 下单、ALO 改单、撤单都走优先通道且不经过 speed bump；speed bump 时长不公开、可变；L2 增量是价位级聚合（带序号，无逐单 ID）；成交带 maker/taker 地址；ANT 在 L0–L4 档 maker 0、taker 2.25bp，返佣需 maker 份额 > 1.5%（够不到）；资金费每小时收，RWA 基准为 SOFR+0.5%。
- lighter：Standard 账户费 0，但吃单和撤单都要等 300ms（原文另一处说撤单不延迟，两处冲突，取保守口径）；Premium 费 0.4/2.8bp，吃单等 140ms；撮合是价格时间优先；成交带账户 ID。
- **ANT 已上市**：两所都以 Pyth ANT/USD 为预言机 → H2 可以直接在 ANT 上检验。
- 可证伪点结论：lighter Standard 撤单 ≥ 200ms → 排除 lighter 挂单方向；arcus maker 在我们的规模下没有负费率 → H1 的收益分解不用改。
- 借贷基准：Aave v3 USDC 30 日均 3.60%，SOFR 3.91% → 机会成本 + 机房 ≤ $2.74/天，起约束的是 $12/天。
- 未检查：arcus 量档单位、lighter 强平细则、arcus 的 pythId 4040 是否就是 Pyth Pro ANT/USD、我们 lighter 账户的实际档位。
