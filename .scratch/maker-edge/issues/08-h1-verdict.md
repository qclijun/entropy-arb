# H1 判定：arcus 挂单 + 超限 lighter 对冲，markout 与容量曲线

Type: task
Status: open
Blocked by: 02, 03, 06, 07

## Question

按 02 冻结的口径跑 P1b、P1c，并输出「规模（$/腿）→ 日净利」的容量曲线。逐条对照放弃条件：≥ 1s 的 markout 吃掉 ≥ 100% 的价差收入、在 $N/腿处净利 ≤ 0。成立就写 no-go，存进 `assets/`。

## Answer
