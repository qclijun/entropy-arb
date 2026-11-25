# 规划 SPY 跨平台挂单对冲策略

Label: wayfinder:map

## Destination

基于 entropy-arb，为 SPY「Arcus maker 实际成交后，在 Lighter RH 反向对冲」形成可交给开发的规格与决策路线图。终点是执行、收益预算、风控与验收均有明确决定；本地图阶段不实施交易系统、不连接账户、不运行实盘。

## Notes

- 本地 Markdown 是本次 canonical tracker；子票位于 `issues/`，依赖用 `Blocked by`，前沿按编号选择 open、未认领且所有依赖 resolved 的票。沿用本仓已有 `.scratch/` 惯例。
- 已由用户确认：允许有限交易亏损换取积分或返佣；预算决定见[决定激励目标与交易亏损预算](issues/04-decide-loss-budget.md)，具体金额仍待定。交易净损益、已确认返佣、未兑现积分须分别呈现，未核实收益不能隐含作零或当作确定收入。
- 已由用户确认：正常开仓、平仓均由 Arcus maker 成交触发 RH 反向对冲；部分成交按实际数量立即处理；异常或硬风控允许撤单及 taker 减仓。
- 已由用户确认：单笔规模、总仓位、最大未对冲敞口、对冲时限和最大亏损必须设硬限制；数值待证据齐备后确定，不照抄作者等待亏损恢复的规则。
- 每次会话使用 `grilling` 和 `domain-modeling`；外部事实用 `research`，API 文档查询先读 Context7 指引并使用 `find-docs`。先核对 GLOSSARY.md；决定后的领域术语即时更新。
- 本地图只记录本策略决策，不改变已有只读机会扫描地图。公开作者披露、当前官方规则、拟议方案、用户决定分别标注。
- 当前代码基线：引擎已读执行通路并发发送双腿 taker；Lighter 账户订单流以终态累计结果完成等待，不能直接作为 maker 增量 fill 驱动。详见 [引擎核对证据](assets/engine-baseline.md)。此为限定路径核对，不是全仓缺失能力断言。
- 研究使用隔离临时克隆与 `research/spy-*` 分支，只提交研究文件、推送分支且不创建 PR或合并；主工作区现有未跟踪研究、策略和术语文件保持可恢复。
- 地图创建轮不人工解决决策票；research 可并行完成，其余每个会话至多解决一票。每轮交接保存在 `handoff.md`。

## Decisions so far

<!-- 用户对目标与范围的确认属于 Notes。已关闭票的答案只存票内，此处仅放摘要链接。 -->

- [核实 SPY 合约身份与可对冲时段](issues/01-verify-spy-contracts.md)：已区分两端永续及同名现货，明确数量、结算及时段的剩余证据缺口。
- [核实 maker 成交与 RH 对冲接口保证](issues/02-verify-execution-lifecycle.md)：已定位官方订单与成交核对能力及恢复保证边界，未公开的幂等和补发保证保留 UNKNOWN。
- [核实费用返佣与积分证据](issues/03-verify-fees-incentives.md)：已核对市场专属费用、返佣和多维积分规则；账户实际资格及积分现金价值仍未知。
- [决定激励目标与交易亏损预算](issues/04-decide-loss-budget.md)：采用每日及活动累计净损失预算，独立激励不回补；停止新增风险时继续对冲和减仓，金额后定。
- [决定合约准入证据与未知项处理](issues/10-decide-contract-admission.md)：证据齐备才准入，USD 换算须显式核实；支持已验证的休市定价，当前必要 UNKNOWN 仅允许观察/模拟。
- [决定报价基准与开平仓规则](issues/05-decide-quote-entry-exit.md)：加成窗内双边买一卖一报价，按真实净仓匹配；成交侧等批次退出再补，设新增磨损门槛与持有硬时限，数值后定。
- [决定分笔对冲与异常恢复状态模型](issues/06-decide-fill-hedge-recovery.md)：数量由账本推导、按差额对冲；REST 成交为准并按 tradeId 去重；最多一个未平批次，原单余量留驻不上调；结果不明先查后定，重启先补拉对账再报价；时限与容差数值交风险票。
- [决定风险门禁与紧急退出优先级](issues/07-decide-risk-escalation.md)：沿用 Ondo 四级并加“仅减仓”；机制验证每侧 $2k、日/活动预算 $20/$150、未对冲 $500 10 s 升 L2；磨损、持有时限、改价与波动/基差阈值交[采样任务票](issues/11-task-spy-depth-sampling.md)。
- [决定执行核心契约扩展与交易批次视图](issues/08-decide-module-seams.md)：沿用 Ondo 核心；新增 Arcus 适配层（首版无改单，重挂按批次余量）与批次视图纯函数（序号锚点增量重放）；扩展经济乘数、分场所容差、预算日界、窗口类型与“仅减仓”；场所契约测试覆盖四个适配层；实现另起 build 图。
- [决定公司行动与结算事件窗口的开仓规则](issues/12-decide-corporate-action-window.md)：普通除息前一交易日 09:30 ET 至除息日 10:00 ET 禁开，改每股价值的事件从 Arcus 列出到 Lighter 新市场复核准入止；窗口起点按持有到期收尾；意外跨事件 L3、按 RH 剩余腿减 Arcus，结算按 mark 记账；磨损不扣股息。

- [SPY 双所只读盘口与成交采样](issues/11-task-spy-depth-sampling.md)：六项定值进 `spy-maker.params.yaml`：磨损 $2（base $1k）、持有 900 s、改价 2 bps / 60 s、波动 24 bps、基差 10 bps；成交时延交回放与沙盒。
- [决定验证门槛与最终规格结构](issues/09-decide-validation-spec.md)：规格汇编为 `docs/strategies/spy-maker-hedge-spec.md`；三道门 + 机制验证，回放用脚本注入成交，U1/U5/U7 在沙盒与最小单门实测关闭，停止条件只看安全与正确性。

## Not yet specified

- 若研究暴露只有登录账户、特定费率档位或活动身份才能核验的约束，再明确需要何种只读证据以及如何取得；当前不请求密钥或账户操作。
- 激励若依赖尚未公开的计分或结算机制，研究后再判断能否定义可审计的经济目标，或需要收缩本次目标。

## Out of scope

- 本阶段的代码实施、账户连接、授权、下单、资金划转或实盘部署。
- 推广到个股、多标的、多平台组合，以及改造现有只读机会扫描地图。
- 承诺盈利、固定积分现金估值、补造作者未披露的参数，或用“等回本”替代风险上限。
