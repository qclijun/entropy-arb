# H1 判定：arcus 挂单 + 超限 lighter 对冲，markout 与容量曲线

Type: task
Status: open
Blocked by: 02, 03, 06, 07

## Question

按 02 冻结的口径跑 P1b、P1c，并输出「规模（$/腿）→ 日净利」的容量曲线。逐条对照放弃条件：≥ 1s 的 markout 吃掉 ≥ 100% 的价差收入、在 $N/腿处净利 ≤ 0。成立就写 no-go，存进 `assets/`。

## Comments

- 2026-12-09 策略层 v1：`entropy_arb/cross/h1.py` + `tools/h1screen.py`（测试 `tests/test_h1.py`）。只在 arcus RTH 挂 ALO；公允价 = arcus microprice + k·(lighter 相对 arcus 的偏离 − 60s EMA 基差)；净敞口 > $2,000 时在 lighter 吃单对冲回 $1,000（+300ms）；arcus 毛仓位上限 $4,000；RTH 结束把净敞口对冲到 0；收益拆成六项（价差、30s 逆选、费用、资金费、对冲穿价、库存余项），六项之和 = 总额。OFI、Hayashi-Yoshida、information share 留在 06，等 VPS 数据。
- **延迟敏感性粗筛的判读规则（2026-12-09，在看任何 RTH 结果之前写下）**：用本机录的 ANT L2 数据，取 2026-12-10 与 12-11 两个 UTC 日；网格为 延迟 {5, 20, 50, 100, 300}ms × 队列 {averse, prop} × k {0, 1}，共 20 组，计入 N_trials（+20 × 天数无关，按组合数 +20）。
  - 如果 **5ms 与 20ms、prop 队列（偏乐观）、两种 k 的日均 total 都 ≤ 0**，建议搁置 H1，不租 VPS。
  - 如果有任何一组 ≥ $12/天，建议尽快开 VPS，让 05 的录制开始计天。
  - 介于两者之间：H1 继续，但先看六项里是哪一项在亏钱，再决定是否值得在 VPS 上投入。
  - 这只是粗筛，结论是建议性的；正式判定仍然按 02 和 02b，只用 VPS 数据。

## Answer

- 2026-12-09 15:50（粗筛结果出来前）：对冲腿改成每个 Lighter 帧最多吃到顶档挂单量，剩余部分等下一帧；新增 `max_backlog_usd`、`end_unhedged_usd`。只去掉乐观偏差，没动任何冻结参数。另外排了一次只看耗时的冒烟跑：12-09 18:10 CST 跑 12-09 部分日（约 1 小时 RTH），PnL 输出丢到 /dev/null 不看、不算 trial；耗时和内存写到 `assets/08/smoke-20261209.time`，用来确认 12-12 的正式粗筛能跑完。
