# 对冲成本 阶段 1 度量（2026-12-05，只读）

样本：`live/logs/maker-live.db` + `logs/xbooks-1s/2026-12-05/lighter.SNDK.csv`（1 s Lighter 盘口，开录后 53 笔 Ondo 成交）。成本口径 = 对冲 FIFO 损益（bps of notional），Ondo 手续费另计。

## 1. 延迟链（63 笔对冲）
| 段 | p50 | p90 |
| --- | --- | --- |
| Ondo 撮合 → WS 推送 | ~0.01 s | — |
| 推送 → 对冲意图 | 1.07 s | 2.50 s |
| 意图 → Lighter 成交 | 1.76 s | — |
| 成交 → 终态确认 | 1.35 s | — |

主因：`rate_limit.lighter_per_sec: 1`（Standard 档 60 次/分，含 sendTx）把 fetch_fills / place / query 串行限流；另有 Standard 档 300 ms taker 延迟、经 Mihomo 代理的 REST（复用连接 0.12 s，新 TLS 0.75 s）。

## 2. Lighter 中间价围绕成交的路径（53 笔，bootstrap 95% CI）
| 相对成交时刻 | 对我们不利的变动 |
| --- | --- |
| −5 s → 0 | −1.93 bps |
| −1 s → 0 | −1.19 [−1.69, −0.74] |
| 0 → +1 s | −3.41 [−4.21, −2.67] |
| 0 → +2 s | −3.89 |
| 0 → +5 s | −4.52 |
| 0 → +30 s | −3.94 |

成交带信息（被挑单）；成交后 1 s 内已走完大部分，30 s 内基本不回归。

## 3. 成本拆分（53 笔均值 −6.36 bps）
- Lighter 半价差：p50 0.99 bps（p10 0.49 / p90 1.48）。
- 对冲时点前的漂移：≈ −3.9 bps（对冲 ~2.8 s 落地）。
- 剩余 ≈ −1.5 bps：成交时我们的价格相对 Lighter 公允价已经吃亏（护栏只要求距离 ≥ 1 bps）。

## 4. 反事实：收紧护栏撤单线（同一样本）
| 撤单线 X | 避开成交 | 被避开那批的均值 | 留下那批的均值 | 挂单时间损失 | 每 $10k 成本 |
| --- | --- | --- | --- | --- | --- |
| 1.0（现行） | 6/53 | +26.5 | −10.6 | 6.9% | 6.18 → 11.29 |
| 2.0 | 17/53 | +3.3 | −10.9 | 17.3% | → 10.00 |
| 2.5 | 23/53 | −1.9 | −9.8 | 22.1% | → 8.35 |
| 3.0 | 31/53 | −5.2 | −8.0 | 35.1% | → 9.40 |

结论：按秒级公允价收紧护栏**不降成本**——离公允价近的成交反而赚钱，亏的成交在秒级快照里看不出来（挑单发生在 1 s 以内）。护栏保持 1/2 bps。

## 5. 杠杆估算
| 杠杆 | 预期节省 | 代价/风险 | 置信度 |
| --- | --- | --- | --- |
| 对冲提速 2.8 s → ~1 s（去掉对冲路径上的 REST 同步，改用 Lighter WS 成交/订单状态；对冲单优先级高于查询） | ~0.5 bps（−3.9 → −3.4） | 代码改动，需测试 | 中 |
| 再提速到 <1 s | 未知，需亚秒数据；300 ms 是 Standard 档的下限 | Premium 档 taker 2.8 bps，远超收益 | 低 |
| Plus 档（4000 sendTx/分） | 让限流不再卡对冲 | 每笔 0.5 bps 手续费，≈ 节省额 | 不划算 |
| 收紧护栏 | 负 | 见 §4 | 高 |
| 对冲带（不逐笔对冲、等反向成交抵消） | 省半价差 ~1 bps + 漂移的一部分 | 承担方向风险；30 s 内不回归，持有无优势 | 低 |

总体：对冲成本主体（~3.4 bps）是成交后 1 s 内的逆向选择，属于挂单拿奖励的"入场费"，执行层能压缩的上限约 0.5–1 bps。真正的判断标准是 每 $10k 成交的奖励 vs 成本（当前 ~$6/10k），需要第 6 周奖励到账后对账。

## 未做
- 阶段 0 亚秒原始 tick 录制（WS 逐条落盘），没有它无法量化 <1 s 内的漂移。
- 同一时期 Ondo 自身盘口的微价格（microprice）信号未测。

## 阶段 2 实施（2026-12-05，用户批准）
- 根因修正：Hedger 每步先 REST 拉一次 Lighter 成交，`lighter_per_sec: 1` 的令牌每步被它吃掉，对冲 IOC 总要排队等下一个令牌；主循环也被它拖成 ~1 步/秒。实例 hedge-629：Ondo 推送 47.08 → Ondo REST 入账 47.40 → 意图 47.94 → Lighter 成交 49.67（意图后 1.73 s，其中 ~1 s 是等令牌）→ REST 入账 51.01。
- 改动：`hedge.idle_sync_sec`（实盘 10 s）——无在途 IOC 时最多每 10 s 拉一次；有在途 IOC 时只在 `_settle` 里拉；LOST 待对账时照拉。我方 IOC 在 `_pending` 清掉前必入账，所以下单前不拉不会错算 diff；外部成交（强平/人工）最迟 10 s 看到，30 s 对账兜底。默认 0 = 旧行为（SPY 不受影响）。
- 预期：意图 → Lighter 成交 1.7 s → ~0.45 s（RTT + 300 ms），推送 → 意图 0.86 s → ~0.35 s；合计 ~2.6 s → ~0.8 s。按 §2 路径约省 0.5 bps+，下次开窗用账本时间戳验证。
- 未改：成交后靠 REST 入账（~1.3 s）仍挡住紧接着的下一笔对冲；改成按 WS 成交入账有重复记账风险，等新数据再定。
- 亚秒录制：`tools/tickrec.py` + `entropy-tickrec.service`（常驻），`logs/ticks/<UTC 日期>/lighter.SNDK.csv`，每次最优价/量变化一行，`recv_ms,srv_ms,...`。本机时钟比 Lighter 帧时间约慢 20 ms，分析时用 srv_ms 对齐 Ondo 成交的交易所时间。

## Lighter WS 成交入账（2026-12-05，用户批准）
- 核实：官方文档 `account_all_trades/{账户}` 推送与 REST `/trades` 同一 Trade 结构；主网只读实测订阅首帧 50 笔全部在 REST 中，`_fill()` 解析 50/50 一致（差异只在"为零省略"的可选字段 maker_fee / maker_position_sign_changed，IOC 用 taker_fee 不受影响）。`account_market` 首帧不带历史成交。
- 实现：账户 WS 多订阅 `account_all_trades`，只处理 update（首帧是历史，归 REST），只取本市场、只取本账户成交，转成 Fill 推给订阅者并唤醒主循环；强平 / 交割类型照样置位。Hedger `book_pushes`（配置 `hedge.book_ws_fills: true`）先入账推送成交，在途 IOC 已入账就直接收尾；没收到推送时下单 1 s 后回退 REST。账本按 (venue, fill_id) 去重，REST 迟到的同一笔是空操作。
- 测试与变异：5 个变异（不入账推送 / 总是拉 REST / 永不回退 / 不过滤账户 / 入账首帧）均被测试抓到。
- 待验证：实盘推送到达时间（预期成交后 ~30 ms，对比 REST 1.3 s）。

## 阶段 0 实施（2026-12-05，用户批准）
- `tools/tickrec.py`（服务 `entropy-tickrec`，常驻）按 UTC 日写 `logs/ticks/<日期>/`：
  - `lighter.raw.tsv.gz` / `ondo.raw.tsv.gz`：两所公开频道每一帧原样落盘（Lighter order_book + trade；Ondo depthBooksPerps + tradesPerps，公开频道免登录，不碰实盘会话），每行 `墙钟 ms<TAB>单调钟 ns<TAB>原始帧`；交易所时间戳在帧内。每 5 s 刷一次盘，SIGTERM 正常收尾。
  - `lighter.SNDK.csv` / `ondo.SNDK.csv`：最优价/量变化逐行，带服务器时间。
  - `clock.csv`：每分钟 chrony tracking。
  - `rtt.csv`：每分钟两所 × 两条路径（默认 TUN = 实盘路径；mihomo DIRECT 口 7898），新连接与复用连接各一次。
- 账本：Lighter 对冲 `place_result` 新增 `t_send`（过了限流、开始签名）与 `t_tx_ack`（sendTx 返回）。延迟链现为：Ondo 撮合（fill.ts）→ 收到推送（fill_push）→ 对冲意图（intent）→ 开始签名（t_send）→ sendTx 返回（t_tx_ack）→ Lighter 成交（fill.ts）→ WS 确认（place_result.ts）。
- 首批探测（复用连接）：Lighter TUN ~110 ms vs DIRECT 26–62 ms；Ondo TUN ~125–138 ms vs DIRECT 300–960 ms（DIRECT 到 Ondo 更差）。阶段 2「交易所接口绕开代理」只对 Lighter 有望，需更多样本。
- 未做：Ondo 私有订单推送原始帧（只在实盘进程里有；账本已有 fill_push / place_result / order_final 时间）；Lighter 完整深度只在原始帧里，CSV 只记最优价。
