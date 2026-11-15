# 04: Arcus 适配层与场所契约测试套件

**What to build:** `entropy_arb/maker/venue_arcus.py` 实现现有 `Venue` 协议，并把场所测试提成共享契约套件。依据 08 票与 02 票的接口证据。

- 场所名 `arcus:<env>:<account>`；首版**不提供改单**；跟价 = 撤单 → 等终态 → 按剩余量重挂。
- 下单三态：200 明确或短等待内见单 → ACCEPTED；`POST_ONLY_WOULD_CROSS` → REJECTED_POST_ONLY；202 且窗口内无确认 → UNKNOWN。
- 撤单 202 只表示受理，终态由核心 `query_order` 确认；`query_order(coid)` 在适配层内做 clientId→orderId 映射并回落 open 快照与 history。
- `fetch_fills` 按微秒窗口分页、游标留重叠；推送按账户 `sequenceNumber` 丢弃更旧更新；dead-man `scheduleCancel` 心跳挂在 `start_tasks`。
- 成交与仓位使用 Arcus 解码后的基础量，经济换算在核心完成。

**Blocked by:** 01

**Status:** todo

- [ ] 契约套件覆盖下单三态、202 非终态、clientId 映射、窗口分页重叠、仓位读取、推送去重
- [ ] Ondo、Lighter、模拟器、Arcus 四个适配层跑同一套契约测试全绿
- [ ] Arcus 无改单能力有测试（调用即失败）
- [ ] dead-man 心跳在 `start_tasks` 中可见

## 实现备注
