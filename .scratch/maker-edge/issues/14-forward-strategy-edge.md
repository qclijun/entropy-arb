# H4：参数冻结的前向策略（logs/forward/20261022-0050）是不是真实的优势

Type: task
Status: claimed
Blocked by: 02, 11

## Question

10 的粗筛显示，参数在 2026-10-22 冻结的前向回放（11 个配对，每腿约 $500）在 18 个覆盖日上平均每天赚 $4.51，按 ×4 放大到 $2,000/腿约为 $18/天，而且收益不依赖事件。

先按 `00-edge-hypotheses.md` 的格式补一页假设：对手方是谁、为什么会持续亏、这个机会什么时候消失。然后回答以下三个可证伪的问题：

1. 换成一手数据后还剩多少？在已有逐笔或 1s 盘口的时段（xbooks-1s 从 11-30 起、tickrec），用实际深度和延迟重放同样的冻结参数，看收益是否仍为正、是否 ≥ 分钟版的 50%。
2. 资本是否放得下？11 个配对 × $2,000/腿 × 2 腿时，两所的保证金占用、杠杆和最大回撤能否满足 $10k 和 $1,000 的上限。
3. 选择偏差：这个策略族在 11 统计的 N_trials 下，Deflated Sharpe 是否仍然显著。

## Comments

- 2026-12-09 14:00 CST 起 `entropy-tickrec-f1.service`（user systemd）录到 `logs/ticks-f1/`：lighter 的 DRAM、EWY、NBIS、PRL、SNDK、XIAOMI（order_book + trade）；Hyperliquid 的 io 与 xyz 两个市场（fast l2Book 5 档约 0.5s + trades 带买卖双方地址，另有默认 20 档 l2Book）。HL 只推整本快照（带 `time`），没有带序号的增量，这已经是 HL 公共数据的最细粒度。没有录 lighter-rh 的 SNDK（只影响 1 个配对）。HL 订阅时先推一批近期成交，分析时按 `tid` 去重。
- 问题 1 的数据门槛：先攒 ≥ 7 个覆盖日，再按冻结参数用 L1/L5 实际深度重放，与同期分钟版对比。
- 2026-12-09 假设页与问题 2：[`assets/14/h4-hypothesis-and-capital.md`](../assets/14/h4-hypothesis-and-capital.md)。$10k 按 5x 只放得下约 ×2（4 个场所各自峰值 ÷ 5 之和 $8.8k）；×2 时分钟版加回资金费约 $11.2/天，扣机会成本约 $10.1 < $12。分钟快照的偏差方向不确定，所以还不能停止 H4，但问题 1 的门槛实际上提高到「一手数据收益 ≥ 分钟版的约 117%」。另一个风险：io 退出 growth mode 后吃单费约 ×10，优势会消失（PRL 已经不在 growth mode，这个配对亏损）。

## Answer
