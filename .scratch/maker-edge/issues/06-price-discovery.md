# 价格发现：Hayashi-Yoshida 领先滞后 + information share

Type: task
Status: open
Blocked by: 05

## Question

对 lighter、arcus 和预言机/标的价格（只在有标的的品种和美股盘中）分别做：HY 互相关领先滞后曲线（10ms 到 5s）、Hasbrouck information share 的上下界、microprice 与 OFI 对 100ms/1s/5s 中价变化的预测力，以及加入「标的 − 永续中价」后的增量 R²（预测 P2a、P2b）。按盘中、盘外分开。

## Comments

- 2026-12-09 H1 需要的最小部分已经放进 `entropy_arb/cross/h1.py`：arcus microprice，以及 lighter 相对 arcus、扣掉 60s EMA 基差后的偏离（k 为权重）。OFI、Hayashi-Yoshida、information share 等 VPS 数据到位后再做。

## Answer
