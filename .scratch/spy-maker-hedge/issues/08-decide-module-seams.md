# 对齐 Ondo 执行核心：补 Arcus 适配层与交易批次视图

Type: grilling
Label: wayfinder:grilling
Status: resolved
Assignee:
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 05, 06, 07

## Question

执行核心的模块边界已由[决定执行核心模块边界](../../ondo-lp-maker/issues/05-decide-core-seams.md)定下（场所适配层、订单生命周期、对冲执行器、只追加账本、纯函数策略接口、风险门禁、限频调度）。本票只回答：Arcus 适配层怎样满足该契约（改单作为可选能力，以及 RH IOC 的部分成交和结果不明处理）；交易批次视图（净额匹配、首笔成交起算持有时限）怎样从账本事件推导；05–07 的执行和恢复规则中有哪些是核心契约无法表达、需要扩展的？不把实现代码带进地图。

## Context

2026-11-08 由 Ondo 地图改写：原问题"如何划分模块边界"已由 Ondo 核心定下，本票改为对齐。

依赖[决定报价基准与开平仓规则](05-decide-quote-entry-exit.md)、[决定分笔对冲与异常恢复状态模型](06-decide-fill-hedge-recovery.md)和[决定风险门禁与紧急退出优先级](07-decide-risk-escalation.md)。

本票解析模块边界时另用 `codebase-design` 技能；平台路由证据由[核实 SPY 合约身份与可对冲时段](01-verify-spy-contracts.md)持有。

## Answer

沿用 [Ondo 执行核心](../../ondo-lp-maker/issues/05-decide-core-seams.md) 的既有模块边界：不复制核心、不新建包，只记录 SPY 需要新增或放宽的地方。

### 代码布局

| 文件 | 作用 |
| --- | --- |
| `entropy_arb/maker/venue_arcus.py` | Arcus 适配层，实现现有 `Venue` 协议 |
| `entropy_arb/maker/batch_view.py` | 交易批次视图（纯函数） |
| `entropy_arb/maker/strategy_spy.py` | SPY 策略 `decide(snapshot)` |
| `entropy_arb/maker/risk.py` | 新增 `REDUCE_ONLY` 级别 |
| `entropy_arb/maker/hedge.py` | IOC 判 LOST 后先强制对账定案 |
| `core.py` / `ledger.py` 等 | 配置化：经济乘数、分场所容差、预算日界、窗口类型 |

不引入新的协议基类；门禁、限频调度、账本沿用现有实现。Ondo 侧默认值保持当前行为，由现有测试守住。

### Arcus 适配层

- 场所名 `arcus:<env>:<account>`；去重由 `fill_id = orderId:tradeId` 承担，账本 UNIQUE(场所, fill_id) 即 06 票的去重键。
- 下单结果分类：200 且状态明确，或短等待内从 orders 推送看到该单 → ACCEPTED；`POST_ONLY_WOULD_CROSS` → REJECTED_POST_ONLY；202 且等待窗内无确认 → UNKNOWN，交核心查单。
- 撤单 202 只表示受理，终态由核心 `query_order` 确认。
- `query_order(coid)` 在适配层内完成 clientId→orderId 映射，查不到时回落 open 快照与 history。
- `fetch_fills` 按微秒窗口拉取、游标留重叠、分页走完。
- 推送按账户 `sequenceNumber` 丢弃更旧更新；dead-man `scheduleCancel` 心跳挂在 `start_tasks`。
- 成交与仓位用 Arcus 解码后的基础量，经济换算在核心完成。
- **第一版不提供改单**。跟价 = 撤单 → 等终态 → 按剩余量重挂，因此 06 票的“原单”落为**开仓订单链**：重挂量 = 批次目标量 − 链上已成交，不产生补单。`MODIFY_CANCELED` 双事件规则保留但暂不触发。

### RH 适配层与对冲器

- RH 复用 `venue_lighter.py`，配置 RH 的 base URL、chain ID 与独立密钥；限频按 Standard 档 60 笔/分钟。
- 对冲器扩展一处：IOC 判为 LOST 后必须先对 RH 做一次仓位对账，差额写成对账调整事件，之后才允许按新差额发单，满足 06 票“先查后定、不盲发”。

### 交易批次视图

- 纯函数 `derive_batch_view(fills, orders, *, since_seq) -> BatchView`；`BatchView` 为冻结 dataclass（方向、未平基础量、经济量、首笔成交时间、归属手续费与资金费、各侧是否在等批次退出）。
- 顺序按场所成交时间排，同时间再按 `fill_id`；不按账本写入顺序。
- 不持久化批次事件，重启后从成交重新推导，首笔成交时间自然恢复。
- 成本归属按 06 票：真净仓匹配、最多一个未平批次、跨批次按数量拆分手续费、RH 成本归触发它的批次、资金费归当时唯一未平批次。
- 重算边界：正常从“当前未平批次起点成交”的序号锚点增量重放；补拉到早于锚点的成交时整体重放并写“锚点回退”事件；每 N 轮从零重算一次比对，不一致按 06 票的对账不一致处理（L2）。

### 核心扩展清单

| 扩展点 | 位置 | 说明 |
| --- | --- | --- |
| 经济乘数换算 | 核心对冲目标 | −Arcus 基础量 × m_A / m_L |
| 分场所对账容差 | 核心对账 | Arcus 0.001 SPY / RH 0.01 SPY，各自比较 |
| 亏损期间类型 | 账本与门禁 | 可配置：Ondo 周 + 累计，SPY 台北日 + 活动累计 |
| 时间窗口类型 | 核心 | 可配置：Ondo 周末窗口，SPY 加成窗口 |
| `REDUCE_ONLY` 级别 | `risk.py` | 撤开仓部分、保留可核实减仓挂单；不依赖 Arcus reduce-only 标志 |
| 策略快照字段 | `strategy_spy.py` 输入 | 增：两所盘口、批次视图、当前级别、两层预算余额、加成窗口状态；只增不改 |
| taker 收尾 | 复用 `unwinder` | 滑点上限 15 bps，仅减仓级别内自动执行 |

SPY 策略内部负责：拆每侧挂单的平仓量与开仓量、磨损检查与预算预留、仅减仓级别下只返回平仓量。

### 场所契约测试

把现有场所测试的通用部分提成一份**场所契约测试套件**，Ondo、Lighter、模拟器、Arcus 四个适配层跑同一套：下单结果分类、`query_order` 的 clientId 映射、撤单 202 非终态、`fetch_fills` 窗口分页与重叠、仓位读取、推送 `sequenceNumber` 去重。真实网络部分用录制夹具。适配层“完成”的定义是契约测试全绿，而不是为 Arcus 另写一套。

### 边界与后续

- 本图不写实现代码；实现另起 `spy-maker-hedge-build` 图（对应 `ondo-lp-maker-build`），在 09 验收规格关闭后拆票。
- 09 仍需覆盖：批次视图的乱序、补拉与锚点回退，契约测试夹具，仅减仓下的报价行为。
