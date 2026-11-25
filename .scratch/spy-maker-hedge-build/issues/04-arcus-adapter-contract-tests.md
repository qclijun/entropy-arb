# 04: Arcus 适配层与场所契约测试套件

**What to build:** `entropy_arb/maker/venue_arcus.py` 实现现有 `Venue` 协议，并把场所测试提成共享契约套件。依据 08 票与 02 票的接口证据。

- 场所名 `arcus:<env>:<account>`；首版**不提供改单**；跟价 = 撤单 → 等终态 → 按剩余量重挂。
- 下单三态：200 明确或短等待内见单 → ACCEPTED；`POST_ONLY_WOULD_CROSS` → REJECTED_POST_ONLY；202 且窗口内无确认 → UNKNOWN。
- 撤单 202 只表示受理，终态由核心 `query_order` 确认；`query_order(coid)` 在适配层内做 clientId→orderId 映射并回落 open 快照与 history。
- `fetch_fills` 按微秒窗口分页、游标留重叠；推送按账户 `sequenceNumber` 丢弃更旧更新；dead-man `scheduleCancel` 心跳挂在 `start_tasks`。
- 成交与仓位使用 Arcus 解码后的基础量，经济换算在核心完成。

**Blocked by:** 01

**Status:** done

- [x] 契约套件覆盖下单三态、202 非终态、clientId 映射、窗口分页重叠、仓位读取、推送去重
- [x] Ondo、Lighter、模拟器、Arcus 四个适配层跑同一套契约测试全绿
- [x] Arcus 无改单能力有测试（调用即失败）
- [x] dead-man 心跳在 `start_tasks` 中可见

## 实现备注（2026-11-25）

- **新增 Arcus 适配层（[venue_arcus.py](../../entropy_arb/maker/venue_arcus.py)）**：
  - 实现 `ArcusCredentials`（环境加载与公钥派生校验、`arcus:<env>:<address>:<account_index>` 命名与 testnet/mainnet URL 隔离）、`ArcusRest`（Ed25519 RFC 8032 `Scheme 1` op=1/2 canonical payload 签名与 `Scheme 2` legacy 签名、`PostOnlyReject` / `OrderNotFound` / `AlreadyTerminal` / `LiquidationError` 映射）、`ArcusVenue` 与 `ArcusWS`。
  - 下单三态与生命期：`200` 明确状态与 `202` 短窗 WS `orders` 确认分类 `ACCEPTED` / `REJECTED_POST_ONLY`，超时无确认为 `UNKNOWN`（202 `ACK` 不覆盖已到达的 WS 明确状态）；`cancel()` 将 202 `CANCEL_ACKNOWLEDGED` 保持为非终态，由核心 `query_order(coid)` 通过本地 `clientId -> orderId` 映射及 `/v1/openOrders` + `/v1/orders` 回退核实终态；`supports_modify = False`，调用 `modify_order()` 直接抛出 `NotImplementedError`。
  - 补查与推送：`fetch_fills()` 按微秒窗分页及重叠边界去重（`fill_id = f"{orderId}:{tradeId}"`，游标不回退早于 `from_us`）；`position()` 支持正负及 `side="SHORT"` 符号解析并返回解码后基础量；WS 按频道维护单调 `sequenceNumber` 去重、重连重置序号，支持 `l2Orderbook` 的 `degraded` 重订阅；`start_tasks()` 启动 WS 与 `scheduleCancel` dead-man 心跳任务（默认 5 s / 15 s）。
- **新增共享契约套件与 Arcus 单测**：
  - [test_venue_contract.py](../../tests/test_venue_contract.py)：同一套离线契约测试参数化覆盖 `sim`、`ondo`、`lighter`、`arcus` 四个适配层。
  - [test_spy_venue_arcus.py](../../tests/test_spy_venue_arcus.py)：覆盖 Ed25519 签名、202/WS 竞态、HTTP 400 `POST_ONLY_WOULD_CROSS` 与终态撤单、历史回退、微秒分页重叠、`SHORT` 仓位符号、`margin_ratio`、`degraded` 重订阅、禁用改单及 `deadman` 心跳。
- **隔离性与测试结果（全程未连接实盘或发单）**：
  - 既有 Ondo / Lighter / Sim 代码与 `tests/test_maker_*.py` 均未修改。
  - `.venv/bin/pytest tests/test_venue_contract.py tests/test_spy_*.py tests/test_maker_*.py -q`：**346 passed, 1 skipped**。
  - `mypy --python-executable .venv/bin/python --ignore-missing-imports entropy_arb/maker tests/test_venue_contract.py tests/test_spy_venue_arcus.py`：**0 errors**（27 files）。
  - 全量 `pytest -q`：**424 passed, 1 skipped, 19 subtests passed**（仅既有 `tests/test_dashboard.py::test_renders_key_numbers` 因 80 列截断失败）。
