# 核实 SPY 合约身份与可对冲时段

Type: research
Label: wayfinder:research
Status: resolved
Assignee: qclijun (research agent: spy_contracts)
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by:

## Question

根据当前官方文档、合约目录和公开接口，Arcus 与 Lighter RH 的 SPY 分别是什么产品、市场标识、合约单位、报价与结算币种、价格源、交易时段及休市/停牌行为？哪些事实足以支持数量匹配，哪些差异构成剩余基差或不能开仓的情景？保留无法公开确认的 UNKNOWN，不把同名视为等价。

## Comments

- 已先认领；新上下文 research agent 在隔离克隆 `/tmp/entropy-spy-contracts-cNcE9H` 工作。
- 研究分支：`research/spy-contracts-2026-11-07`；资产路径：`.scratch/spy-maker-hedge/research/spy-contracts.md`。只提交研究资产、推送分支、不创建 PR 或合并。
- 后续[合约准入决定](10-decide-contract-admission.md)附本轮公开事实复核：Arcus 公司行动进入 oracle 的机制已确认；精确经济数量、结算及 RH 专属时段/定价仍有缺口。原研究快照保留，后续复核并未把全部 UNKNOWN 升格为已证明。

## Answer

已用当前公开目录区分 Arcus SPY-USD 永续与 RH SPY 永续，并排除 RH 的同名现货；双方市场标识、数量精度与可取得的时段信息已记录。现有仓库 entropy 是 Hyperliquid io 路由，不能当作 Arcus 适配器。

双方经济数量/PnL 乘数、结算及公司行动处理、RH 交易日历/停牌/oracle/funding 字段单位仍有 UNKNOWN，不能据同名或相同名义金额认定完全匹配。研究完成表示事实与缺口已被界定，不代表已获实盘准入。

研究事实、公开快照指纹与来源见[合约身份研究资产](https://github.com/qclijun/entropy-arb/blob/de70d64f03fd1ce886ae13eae4f10bd61510a7ce/.scratch/spy-maker-hedge/research/spy-contracts.md)。后续缺口已明确为[决定合约准入证据与未知项处理](10-decide-contract-admission.md)，从地图雾区移出。

独立研究分支已推送：`research/spy-contracts-2026-11-07`；提交 [`de70d64f03fd1ce886ae13eae4f10bd61510a7ce`](https://github.com/qclijun/entropy-arb/commit/de70d64f03fd1ce886ae13eae4f10bd61510a7ce)。未开 PR、未合并。
