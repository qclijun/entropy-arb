# 有没有结构性优势：$10k、回撤 10%、日净利 ≥ $12

Label: wayfinder:map

## Destination

一个 go 或 no-go 的决定，附证据：仓库里是否存在一个结构性优势，能在资本 ≤ $10,000、最大回撤 ≤ 10% 的约束下稳定贡献日均净利 ≥ $12，并明显高于 USDC 借贷收益加机房成本。no-go 也算成功交付。

## Notes

- 起点：[`assets/00-edge-hypotheses.md`](assets/00-edge-hypotheses.md)，即 H1/H2/H3 三个假设与各自的可证伪预测。
- 已知事实（不重新推导）：ANT 是 lighter 领先、arcus 在 1s 内跟随，吃单价差回归在 lag 1 下没有优势；arcus 对 taker 有 speed bump，ALO 不受影响，撤单优先；SNDK 的前向利润来自事件；本机经过代理链，延迟数据不代表机房条件。
- 数据纪律：只用一手数据，包括带序号的 L2 增量与成交、自己订单的全生命周期、链上成交与账户 ID、规则原文、标的参照价。1s/10s 快照和 bbo 推送只能粗筛，不能作结论。
- 冻结纪律：验证标准与放弃条件以 02 提交的 commit 为准；参数冻结后不为「改善结果」重新拟合。每张票的结论都要写明未检查的范围。
- 本机流量经计量节点（见 anomaly-spread-capture 04），所以 L2 录制放在 VPS 上。
- 2026-12-09 14:45 CST 起 `entropy-tickrec-ant.service` 加录 arcus `l2OrderbookUpdates`（`--arcus-l2`，本机，约 2–3 GB/天代理流量）：只用于 07/08 的开发调试，不作为判定证据（判定只用 VPS 数据）。
- 2026-12-09 起 `entropy-tickrec-f1.service` 录 F1 前向策略的 6 个标的（lighter + HL io/xyz），供 14 使用。
- 本图允许执行只读采集和离线分析；租机器、入金、实盘下单是 HITL 票，必须经用户批准。

## Decisions so far

- 2026-12-09 粗筛（1 天，非结论）：arcus ANT 日成交 $95M，taker 名义额 94% 来自同一地址，maker 30s markout 约 +0.4bp；lighter 半价差中位约 0.87bp → 每笔成交都去 lighter 吃单对冲在结构上不成立，H1 只剩库存轧平的变体。见 `assets/screen-arcus-ANT-20261208.txt`。

- [01 规则原文](issues/01-venue-rules-primary.md)：arcus 的 ALO、ALO 改单和撤单都不经过 speed bump 且优先处理；lighter Standard 吃单和撤单 300ms、Premium 吃单费 2.8bp → 排除 lighter 挂单方向，H1 只做库存轧平的变体；**ANT 已上市、两所都以 Pyth ANT/USD 为预言机** → H2 可在 ANT 上检验；起约束的是 $12/天（借贷 + 机房 ≤ $2.74/天）。

- [02 冻结标准](issues/02-freeze-criteria.md)：`assets/02-frozen-criteria.md` 已提交，不得修改；机会成本 $1.07/天，SPRT 0 对 12、α=β=0.05、最长 30 天，判定只看 60/40 的留出段。

- 03 暂定（未判定）：0x5c82 是程序化的长期亏损 taker（arcus 累计 −$398k），盘中让 maker 赚、盘外让 maker 亏；判定要等 05 的 L2 和 ≥ 5 个 ET 日。

- [02b 补充冻结](assets/02b-addendum-h1-rth.md)：H1 只在 arcus RTH（04:00–20:00 ET）挂单；P1a 只在 RTH 内判定；看过粗筛后才定，所以 N_trials 加 1。

- [10 H3](issues/10-h3-event-frequency.md)：**停止 H3**，P3 = $7.51/天 < $12（粗筛，×4 乐观）；前向策略的收益不依赖事件，覆盖日 ×4 约 $18/天 → 开 14。

- [11 选择偏差](issues/11-tried-strategies-dsr.md)：N_trials = 5,000；F1 前向策略的 DSR = 0.405，需要 32 个覆盖日（约 12-23）才可能 ≥ 0.95。

- 14 问题 2：$10k 只放得下 H4 的约 ×2，分钟版乐观估计约 $10.1/天（扣机会成本后）< $12；一手数据需达到分钟版约 117% 才有意义；io 的 growth mode 是单点依赖。

## Tickets

拓扑：`01 → 02 → 04 → 05 → {06, 07}`；`{02, 03, 06, 07} → 08`；`{02, 06, 07} → 09`；`02 → 10`；`11` 独立；`{02, 04, 07, 08|09} → 12`；`{11, 12} → 13`

| 编号 | 工单 | 阻塞于 | 状态 |
| --- | --- | --- | --- |
| 01 | [规则原文](issues/01-venue-rules-primary.md) | 无 | done |
| 02 | [冻结验证标准与放弃条件](issues/02-freeze-criteria.md)（HITL） | 01 | done |
| 03 | [arcus 对手方分类](issues/03-arcus-counterparty.md) | 05（判定） | 暂定结果已出 |
| 04 | [东京 VPS 延迟实测](issues/04-tokyo-vps-latency.md)（HITL） | 02 | open |
| 05 | [VPS 上补录 L2](issues/05-l2-recording.md) | 04 | open |
| 06 | [价格发现 HY + IS](issues/06-price-discovery.md) | 05 | open |
| 07 | [队列 + 延迟回放器](issues/07-replay-queue-latency.md) | 01, 05 | open |
| 08 | [H1 判定](issues/08-h1-verdict.md) | 02, 03, 06, 07 | open |
| 09 | [H2 判定](issues/09-h2-verdict.md) | 02, 06, 07 | open |
| 10 | [H3 事件频率判定](issues/10-h3-event-frequency.md) | 02 | done |
| 11 | [已试策略 DSR/PBO](issues/11-tried-strategies-dsr.md) | 无 | done |
| 14 | [H4 冻结前向策略是否真实](issues/14-forward-strategy-edge.md) | 02, 11 | 录制中 |
| 12 | [$40/腿实盘对账](issues/12-live-40-reconcile.md)（HITL） | 02, 04, 07, 08/09 | open |
| 13 | [前向 SPRT → go/no-go](issues/13-forward-sprt.md)（HITL） | 11, 12 | open |

## Not yet specified

- H2 的标的实时参照价：01 查明两所都用 Pyth；直连 Pyth 是否免费、延迟多少，在 06 定，备选是已录的 arcus `oraclePrices`。

## Out of scope

- 吃单延迟套利（被 speed bump 防御）、在 lighter 挂单并到 arcus 对冲、付费历史数据。
