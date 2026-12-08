# 跨场所价差机会

描述跨场所价差机会与挂单成交后对冲中的收益、数量和风险概念。

## 术语

**开仓候选**：在指定方向和规模下，基于有效的双腿报价、可匹配深度和明确的开仓费用口径，达到约定价差门槛的市场状态。候选成立不要求当前策略仍有加仓额度，也不表示已经完成盈利往返。
_避免混称_：已确认套利、已实现套利利润

**开仓净价差**：在明确的计价与费用口径下，对两腿相同可匹配数量计算卖出收入与买入支出的差额，并扣除双腿开仓手续费后的价差。它不代表包含未来退出成本及持仓成本的往返收益。
_避免混称_：往返净收益、已实现利润

**待复核观察**：已经记录价差迹象，但关键证据尚不足以确认满足开仓候选条件的市场观察。费用口径无法确定时，毛价差应归入此类，不能作为已确认的净价差候选统计。
_避免混称_：已确认机会、净价差候选

**条件候选**：依赖明确列出的费用或币种换算假设才能满足门槛的开仓候选。它需要与相关开仓成本已核验的候选分开呈现，未知项不能隐含记作零。
_避免混称_：成本已核验的机会、确定利润

**实际可匹配容量**：在指定方向下，两腿都能承接的相同基础数量及其统一计价后的名义金额。它可以小于目标规模，不能用目标规模替代实际容量。
_避免混称_：目标下单金额、已成交金额

## 挂单对冲

**maker 成交后对冲**：由被动挂单腿的实际成交触发另一场所的反向交易，以匹配已经成交的标的敞口。挂单腿尚未成交的数量不属于已发生的对冲需求。
_避免混称_：双腿同时成交、发单即完成对冲

**交易批次**：用于归属本策略实际成交、数量和成本的记账单元，可包含分笔成交。它不表示交易所在同一账户内另有一份独立多空实仓。
_避免混称_：独立交易所头寸、虚拟双向未平仓量

**补单**：为补充已成交的开仓报价数量而增加新的同向开仓报价。它与处理已有敞口的补对冲、退出订单不同。
_避免混称_：补对冲、减仓报价

**批次退出完成**：交易批次的被动挂单场所数量已平至零、开出它的原单已确认终态、两所都没有相关在途或结果不明订单，且对冲场所残余小于其最小单量。只有此时才释放该侧开仓额度；单腿归零或撤单受理不算退出。

**批次视图**：由账本成交事件重新推导的当前未平批次状态，含方向、未平数量、首笔成交时间与归属费用，不单独持久化。它描述还要持有多久、还需对冲多少，不等于交易所持仓或账本累计量。
_避免混称_：批次事件、持仓快照、账本余额

**仅减仓**：风控级别之一：撤掉挂单中会增加敞口的开仓部分，只保留可核实的减仓挂单；对冲和减仓照常。它比暂停市场更轻，暂停市场会撤掉该市场全部挂单。

**预估开仓磨损**：在当前可核验盘口下，假设目标新增量被动成交、完成对冲并立即退出后的非负净损失估计。它不是两腿开仓名义价格差，也不是未来实际损失的保证。
_避免混称_：已实现亏损、已锁定收益、积分抵扣后收益

**交易磨损预算**：为获取积分或返佣激励，在约定期间内允许承担的有限 USD 净交易损失额度。独立激励不自动回补该额度。
_避免混称_：无限等待回本、积分价值保证

**净交易损失**：本策略的可退出交易净损益相对预算期间起点减少的非负金额，包含浮动损益、实际交易及资金费用和保守退出成本。交易盈利可以抵减损失，独立激励单列。
_避免混称_：已平仓亏损之和、含积分估值的总收益、高水位回撤

**期望挂单**：策略对某市场每一侧声明的目标价格与希望仍在挂的剩余数量，或声明该侧不挂。它描述目标状态，由执行层决定如何挂、撤、重挂达成；部分成交后的剩余量不会被自动补回。
_避免混称_：下单指令、挂单总量、原始挂单量

**对冲目标量**：策略在某时点认定应在对冲场所持有的反向数量。何时、对冲多少由策略决定；执行层只负责把它与已对冲、在途数量的差额变成真实成交，不重复、不遗漏。
_避免混称_：对冲触发条件、单笔对冲单数量、已对冲数量

**平仓目标量**：策略在某时点要求被动挂单场所的净持仓主动成交到的数量，通常不设；只在兜底平仓或强制减仓时出现。它通过吃单达成，不经过挂单，与描述对冲场所的对冲目标量相对应。
_避免混称_：期望挂单、对冲目标量、持仓上限

**结果不明订单**：场所尚未确认终态、仍可能产生成交的订单，包括请求超时、查询暂未找到、撤单已受理未确认的订单。在确认之前按可能成交计入风险，不重下、不释放额度。
_避免混称_：已撤订单、失败订单、不存在的订单

## 合约准入

**合约准入**：对明确场所环境和市场组合，确认标的、数量、结算关系及可交易条件满足约定证据要求的资格。它不等于下单授权或对价差回归的保证。
_避免混称_：同名即可对冲、账户已就绪、实盘授权

**经济乘数**：表示一单位合约基础数量对应多少共同标的经济敞口的系数。它与数量编码精度、最小下单量、价格和保证金金额不同。
_避免混称_：数量精度、保证金倍数、现货换算比例

**休市定价机制**：基础市场闭市时，用于决定合约参考价格和可交易范围的规则。固定锚点本身不等于盘口或状态连接故障。
_避免混称_：基础市场休市即永续关闭、旧价格必然无效

## 验证

**回放门**：用已采样的两所盘口与脚本注入的成交、故障，在模拟场所上重放执行规则的第一道上线门。它逐条检查账本库存与模拟场所一致、风控级别迁移、恢复路径与动作顺序；不证明成交率、排队位置、反向成交时延、逆向选择与真实滑点。
_避免混称_：回测收益、实盘演练、场所契约测试

## 挂单激励

**竞争深度**：某次奖励快照中，除本策略外，其他参与者在指定距 mid 档内的挂单名义额。估算奖励份额时，本策略挂单不计入竞争深度。
_避免混称_：带内总深度、含我方深度

**前方深度**：同一侧比本策略挂单价更优的其他参与者挂单名义额之和，即对手方市价单成交到本策略之前必须先吃掉的量。它与竞争深度不同：竞争深度按距 mid 档统计，前方深度按本策略挂单的位置统计。
_避免混称_：竞争深度、带内深度、排队位置

**奖励份额**：本策略在某市场的计分占该市场全部计分的比例，按奖励快照取平均。它取决于计分函数和距离权重，不等于挂单名义额占带内深度的比例。
_避免混称_：带内名义额占比、成交份额

**库存上限**：被动挂单场所累积的未对冲净敞口按名义额计的上限，达到即必须对冲或回补。它约束的是已成交的敞口，不是挂单数量。
_避免混称_：挂单上限、总仓位上限、持仓上限

**持仓上限**：被动挂单场所的净持仓按名义额计的上限，无论是否已对冲；按最坏情况计，即加仓一侧仍可能成交的挂单也算在内。达到即停止在加仓一侧挂单，减仓一侧照常。它约束的是对冲后仍需逐步平掉的头寸规模，与只看未对冲部分的库存上限不同。
_避免混称_：库存上限、总仓位上限、挂单上限

## 机会扫描（Opportunity Scanner）

以下词条来自原 `CONTEXT.md`：只读发现与评估价差机会的术语，与上面的执行/对冲词条分开。

**Opportunity Scanner**:
A read-only, continuously refreshed view of price-difference opportunities across the eligible market universe. It discovers and ranks opportunities but never executes trades.
_Avoid_: Screener, trading engine, auto-trader

**Entropy-Anchored Pair**:
The same perpetual contract represented by Entropy on one side and exactly one supported hedge venue on the other.
_Avoid_: Venue pair, cross pair

**Common Contract**:
A perpetual contract listed on Entropy and a supported hedge venue whose normalized identity and available contract metadata establish that both listings represent the same underlying exposure.
_Avoid_: Shared symbol, matching ticker

**Eligible Market Universe**:
The automatically discovered common contracts that remain after configured inclusion and exclusion filters are applied.
_Avoid_: Symbol list, scan list

**Raw Spread**:
The price difference implied by the best opposing quotes of an Entropy-anchored pair, before fees and order-book depth are accounted for.
_Avoid_: Profit, edge

**Executable Net Edge**:
The estimated return available at the scan notional after order-book depth and fees on both legs are accounted for. It excludes quote-basis risk unless the quote assets have been normalized explicitly.
_Avoid_: Spread, guaranteed profit

**Scan Notional**:
The configured USD-sized amount used consistently to estimate executable net edge across the eligible market universe.
_Avoid_: Order size, quantity

**Quote-Basis Risk**:
The unaccounted value difference between the quote assets of an Entropy-anchored pair, such as USDC and USDG.
_Avoid_: Trading fee, spread

**Trading Direction**:
One of the two ways to cross an Entropy-anchored pair: buy on Entropy and sell on the hedge venue, or buy on the hedge venue and sell on Entropy.
_Avoid_: Side, route

**Rankable Opportunity**:
An Entropy-anchored pair with confirmed contract equivalence, fresh order books, and enough depth on both legs to fill the scan notional. Its better trading direction determines its position in the opportunity scanner.
_Avoid_: Candidate, partial fill

## 跨所价差回归

同一合约在两个场所的价差偏离其近期常态后、押注其回归的研究与回测术语。

**中枢**：一对同合约双场所报价的中间价价差在过去一段窗口内的中位数，不含当前时刻；窗口内有效数据不足时无效。它是判断偏离与回归的参照，不是价差的预测值。
_避免混称_：均值、基准价差、fair spread

**偏离**：当前中间价价差减去中枢，以 bp 计。开仓看的是扣除吃盘口成本与费用后的偏离，平仓看的是回到中枢。
_避免混称_：价差（单指偏离时）、信号

**回归配对**：同一合约在任意两个场所的两条挂牌，作为价差回归的研究与回测单位；不要求其中一边是 Entropy。与 Entropy-Anchored Pair 是不同概念。
_避免混称_：跨所配对、场所配对、cross pair

**异常偏离事件**：同一合约在两个场所按最优买卖价计算的开仓价差，相对其过去 24 小时均值扩大超过阈值（默认 100bp）的时刻；同一配对在冷却期（默认 1 小时）内只记一次。它只说明价差出现过，不代表能在某个规模和延迟下成交获利；参照的是 24 小时均值，与以中枢为参照的偏离不同。
_避免混称_：套利机会、偏离（单指此类事件时）、异常价差
