# 价格发现：Hayashi-Yoshida 领先滞后 + information share

Type: task
Status: open
Blocked by: 05

## Question

对 lighter、arcus 和预言机/标的价格（只在有标的的品种和美股盘中）分别做：HY 互相关领先滞后曲线（10ms 到 5s）、Hasbrouck information share 的上下界、microprice 与 OFI 对 100ms/1s/5s 中价变化的预测力，以及加入「标的 − 永续中价」后的增量 R²（预测 P2a、P2b）。按盘中、盘外分开。

## Comments

- 2026-12-09 H1 需要的最小部分已经放进 `entropy_arb/cross/h1.py`：arcus microprice，以及 lighter 相对 arcus、扣掉 60s EMA 基差后的偏离（k 为权重）。OFI、Hayashi-Yoshida、information share 等 VPS 数据到位后再做。
- 2026-12-12 首测完成（探索性，未关票）：新增 `entropy_arb/cross/discovery.py`（HY 分箱近似、Hasbrouck IS、Cont OFI、OLS/增量与样本外 R²）与 `tools/price_discovery.py`，复现命令见报告。HY：lighter 与 arcus 在 ±20ms 内同时（srv/recv 双时钟一致），oracle 慢约 200ms；IS：oracle 下界 ≈ 0，P2a 不成立；增量：oracle 信号 ≤ 0.11bp ≪ 价差且样本外不改善，P2b（oracle 代理标的）不支持；lighter 偏离仅盘外 ANT 样本外有增量。详见 [`assets/06/price-discovery-20261212.md`](../assets/06/price-discovery-20261212.md)（含 7 条变异证明，`discovery.py:52/66/81/89/99/108/154`）。正式判定以 ≥10 个交易日数据在 08/09 复跑为准。

## Answer
