# arcus 对手方：0x5c82 是谁，是否稳定亏 ≥ 0.2bp

Type: task
Status: open
Blocked by: 05（判定要用带序号 L2，并且需要 ≥ 5 个 ET 日）

## Question

预测 P1a：连续 ≥ 5 天里，至少 4 天 `0x5c82bbe3…` 的 30s 名义额加权 markout（站在 maker 一侧）≥ +0.2bp，且美股盘中、盘外分别成立。

做法：用 `logs/ticks-ant` 里所有天的 arcus trades（带 maker/taker 地址），按地址分出 taker 类别（流量占比、单笔规模分布、是否双边、是否与 lighter 链上的某个账户同时成交）。markout 先用 bbo 中价做粗筛；05 的 L2 到位后，用带序号的 L2 重算才算结论。同时查链上或文档，看这个地址是不是中继、金库或积分刷量。

数据缺口：粗筛期 arcus 只录了 bbo，没有 L2 增量；lighter 链上账户 ID 尚未拉取。

## Comments

- 2026-12-09 暂定结果（粗筛）：[`assets/03/report-provisional-20261209.md`](../assets/03/report-provisional-20261209.md)。0x5c82 占 ANT taker 量 92%，程序化、整美元名义额下单、在 arcus 历史累计 −$398k；maker 侧 30s markout 盘中 +0.44 至 +0.85bp，盘外 −0.48 至 −1.06bp；与 lighter 账户没有发现关联。**冻结口径「盘中、盘外分别成立」照字面会因为盘外不成立而停掉整个 H1**，需要用户决定是否另立口径。

- 2026-12-09 用户决定把 H1 限定在 arcus RTH（04:00–20:00 ET），见 [`assets/02b-addendum-h1-rth.md`](../assets/02b-addendum-h1-rth.md)：P1a 只在 RTH 内判定，N_trials 加 1。

## Answer
