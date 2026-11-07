# SPY 实现基线：引擎与 venue 接口事实

日期：2026-11-07。只读核验，不做设计选择、不改仓库、不读密钥、不访问外网或账户。

## 图与覆盖边界
- 父 agent 提供 graph project `home-jerel-workspace-GitHub-entropy-arb`，Tier 2，generation/indexed_at `2026-11-06T18:57:59Z`，status ready。
- 父 agent 已 search `_scan`、`_execute`、`_execute_locked`、reconcile 与 plan；trace `_scan`、`_execute` outbound depth1，均7个callee，结果完整，动态调用仍可能未映射。
- 父 agent 确认 `entropy_arb/engine.py`、`entropy_arb/book.py`、`entropy_arb/venue_lighter.py`、`entropy_arb/venue_hl.py` 的 check_index_coverage 均 no_recorded_issue / metadata_match，无报告缺口，best-effort；类方法查询31项已全页读取。子 agent 本身未得到 MCP 图工具，不声称调用过；按父 agent 图证据定点读源码。

## 已有双腿执行形态
- `entropy_arb/engine.py:136-140`：factory 对 kind=lighter 返回 LighterVenue，其余分支返回 HLVenue。此处没有 Arcus adapter 分支；这只描述该 factory，不作仓库外不存在 Arcus 的结论。
- `:414-437`：执行器持有双 venue 锁，在价格保护界限下通过 asyncio.gather 同时调用买卖双方 send_taker，数量为相同 plan.qty；属于双 taker 同发，非 maker 成交事件触发另一腿。
- `:438-463`：以双方返回的 filled_base 更新本地仓位，以 avg_px 或计划价及费用估记现金，matched=min(bfill,sfill)；记录 matched 的 fill edge。此处 fill edge 是开仓匹配部分价差，不等同策略完整往返盈利。
- `:470-501`：检查 err/unresolved，限流/保证金异常标记 venue；连续执行错误达上限 halted；发出的交易记录与 CSV 含每腿实际成交量、状态。
- `:337-356`：释放双锁后，unresolved 触发对账；其余执行后检查净敞口。

## 净敞口纠偏已有能力
- `engine.py:512-551`：净仓位和超过 net_tolerance_base 后，在承载不平衡的 venue 上执行 reduce_only taker；考虑 rate 状态、venue down、行情新鲜度、锁、最小数量与名义金额、滑点保护。
- `:552-574`：对冲错误/结果不明触发对账；确认的实际 fill 更新 position/cash/volume；低于可对冲最小量会保留敞口等待下轮对账。
- 这是在已有仓位中减仓纠偏，不能直接等同于 Arcus maker 新增成交后在 RH 增开反向仓位的 hedge 模式。

## IOC、成交、post-only 能力能确认到何程度
- `venue_lighter.py:271-290`：send_taker 签名含 is_buy/qty/limit_px/reduce_only；生成 client_order_index；注册 watch 后发 MARKET + IMMEDIATE_OR_CANCEL + DEFAULT_IOC_EXPIRY；数量与价格按各自 decimal 转整数。
- `:292-321`：异常或拒单返回 send-failed；无 feed 返回 sent-unconfirmed/unresolved；等待 account websocket future；超时取消 watcher 并返回 timeout/unresolved。不能据发单成功认定全部成交。
- `:41-90,36`：AccountOrdersFeed 以 client_order_index 关联 pending future；终态缓存最多512项；忽略 in-progress/pending/open；终态使用累计 filled_base_amount、filled_quote_amount、其比值得到 avg_px。此已读通路不把 open 状态中的增量成交作为独立 fill 回调传给 engine。
- `:92-116,225-239`：真实账户 orders WS 与行情 feed 分开启动；ready_to_trade 要求 orders feed ready。行情 notify 调用更新事件，orders feed 用自身 future 完成 settle。
- `venue_hl.py:182-234`：send_taker 是限价 Ioc，含 reduce_only/cloid；exchange 响应不明确时按 cloid 轮询 orderStatus，终态推算已成交数量，超时 unresolved。
- `:253-283`：正常响应解析 filled.totalSz/avgPx；无法立即撮合为 canceled/0；遇 resting 返回 unresolved，而非挂单跟踪流程。
- 已读两个 send_taker 方法固定采用 IOC，不能选择 post-only；已读引擎执行入口也未调用 maker/replace/cancel 生命周期。这是对明确执行通路的限制描述，不从图搜索无结果推导 SDK、平台或其他仓库代码完全没有 maker 能力。
- Lighter venue 使用 conf.lighter_profile 提供 HTTP/WS 配置（:142-150,225-233）；本次不读配置模块、不访问目标端点，因此不独立确认某账户、SPY 市场、RH 环境及真实限额可用。

## 重启与对账证据
- `engine.py:180-194`：实盘启动先 strict fetch/reconcile 两边仓位，再启动 feeds；record-only 明确仅采集不下单。
- `:583-603`：对账避开刚成交的 venue（防 REST 滞后）与尚未到探测时间的 down venue；并发抓取，按参数决定是否随后净敞口纠偏。
- `:605-647`：单 venue 对账持锁；strict fetch 失败抛异常；常规连续失败到阈值暂停 venue、定期探测；恢复后采用链上仓位，并以当前 mid 对仓差近似调整本地 cash。
- `:649-665`：事件或配置周期触发对账，hedge=True。
- `venue_lighter.py:343-350` 与 `venue_hl.py:323-332` 分别通过账户仓位接口取匹配市场/coin仓位。
- `venue_lighter.py:51-53,169` 的 pending/terminal watcher 与初始 client order counter 属实例内存状态；重启源码证据只证明启动仓位重新读取。本轮未证明持久化恢复 maker 挂单、未决订单、在途 hedge、逐笔 fill 去重及精确历史现金账本，也不能把未核实项宣称不存在。

## 交接
本轮目标是核实现有 engine 与 venue 可复用能力及 SPY maker→fill→hedge 的明确缺口。无代码提交，未运行实盘或测试。源码证明已有双 taker IOC 并发、按实际成交记账、结果不明触发对账、reduce-only 净敞口纠偏、启动严格仓位对账与周期恢复。现有成交通道提供订单终态累计结算，不能直接承担 maker 增量成交驱动的持续对冲；已读下单通路也没有 post-only 模式。重启只确认仓位读取，挂单、在途单和逐笔幂等恢复仍待确认。本文件给出源码定位与图覆盖来源；所有未知项均保留，后续由决策票确定行为，不能据此默认用户紧急 taker 或风险额度选择。
