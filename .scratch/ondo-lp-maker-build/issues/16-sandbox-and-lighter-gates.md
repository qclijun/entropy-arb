# 16: 沙盒与 Lighter 最小单上线门（人工）

**What to build:** 完成规格 7.1 第二、三道门，确认真实场所行为与模拟一致。

- Ondo 沙盒：跑通启动流程（全撤 → 补拉成交 → 严格对账）、post-only 被拒、死人开关（停心跳后挂单被撤）、平仓目标量 IOC。
- Lighter 实盘：$10 IOC 开仓再平仓一次，确认 `send_taker` 与成交回报路径、账本入账。
- 需用户提供凭证、资金并在场确认。

**Blocked by:** 07, 11, 12, 13

**Status:** ready-for-human

- [ ] 沙盒四项逐项通过并留日志
- [x] Lighter $10 往返完成，账本与场所持仓一致，残余在容差内（2026-11-20，ETH 代跑）

## 实现备注（2026-11-14）

- **一条命令**（新增 `entropy_arb/maker/live_gate.py`，只读校验 + 极小额成交）：
  - `python -m entropy_arb.maker.live_gate --gate ondo-sandbox --dry-run`（无需凭证，模拟器）
  - `python -m entropy_arb.maker.live_gate --gate ondo-sandbox`（需沙盒 key；**拒绝非沙盒 base URL**）
  - `python -m entropy_arb.maker.live_gate --gate lighter-min --dry-run`
  - `python -m entropy_arb.maker.live_gate --gate lighter-min --confirm-live`（真实 $10 往返，必须显式确认）
  每个检查打印 `PASS / FAIL / SKIP` 与细节，`--json` 落盘；账本是审计日志，默认写到
  `logs/live-gate-<gate>-<UTC>.db`（不碰实盘账本）。
- **Ondo 沙盒四项**（按顺序）：
  1. `startup`：直接走 `Core.start()`（全撤 → 补拉成交 → 严格对账），失败即 `startup_refused` 并 FAIL；
  2. `reconcile`：账本推导持仓 vs 场所仓位，容差 `core.reconcile_tol`；
  3. `post-only reject`：以最优卖价挂买侧 post-only，必须返回 `rejected_post_only`（结果而非异常），若被接受则撤单并 FAIL；
  4. `close-target IOC`：用一张 $10 级 IOC 建仓，再让 `unwinder.step(0)` 反复朝平仓目标量 0 发 reduce-only IOC，最后要求持仓回到步长内、账本与场所一致；
  5. `dead-man switch`：挂一张最优买价后一档的 post-only，等一次心跳后用 `stop` 关闭 WS 任务，再等 25 s，订单必须已不在（否则撤单并 FAIL）。规格 5 s 心跳 / 15 s 超时。
- **Lighter $10 往返**：`Hedger.sync_fills()` 先种子游标（实盘核心同样先种子再交易，否则新账本会漏掉刚下的成交），$10 级 IOC 开仓 → 等终态 → 经 `Hedger` 的同一拉取路径入账 → 反向 reduce-only IOC 平仓 → 断言残余 ≤ `qty_step`、账本 = 场所持仓。
- **干跑覆盖**：`--dry-run` 用 `SimVenue` 跑同一套检查，只有两条「场所才有」的行为标 SKIP（post-only 规则、死人开关）。测试 `tests/test_maker_live_gate.py` 10 个：干跑全 PASS、账本与场所不一致时 startup FAIL、无盘口时 close-target FAIL、Lighter 薄盘口只成交一半会报 `fill booked` FAIL、CLI JSON/退出码、`--confirm-live` 强制、生产 base URL 被拒。
- **未验证**：真实沙盒与真实 Lighter 两条路径**没有运行过**（缺沙盒 key、缺资金、需本人在场）。干跑只证明检查逻辑与账本记录；真实运行要盯的未知项：沙盒 WS 是否推送盘口（没有盘口则 `book` FAIL）、死人开关计时是否随连接关闭生效、Lighter book feed 首次快照延迟。
- **与 17 的关系**：本工单只是验证工具；实盘常驻入口已在 2026-11-14 补上（`entropy_arb/maker/runner.py`，见工单 17 的「实盘入口」一节），本工具不承担运行。

## 评审修正（2026-11-14）

- **场地拒绝不再炸成 traceback**：所有 `place` 走 `_place()` 包装，`VenueError`（含 `OndoError`）变成 FAIL 检查项。真实沙盒最常见的拒单（最小单、重复 coid、保证金）现在会打印 FAIL 并保留账本，而不是让命令中断、连日志都没写。
- **$10 单量按最差成交价取整**：平仓腿限价是 mid − `unwind_slip_bps`，按 mid 算会掉到 Lighter 的 `min_quote_amount` $10 以下；`_gate_qty(meta, ref_px)` 用两端较低价算数量，保证开/平两腿都过最小名义额（新增测试）。
- **平仓走真实 6.2 路径**：不再直接调 `unwinder.step(0)`，而是先 `core._pull_fills()`（未确认推送会正当地挡住减仓）再 `core._unwind()`，并断言账本里有 `close_target` 目标 0 事件；这正是实盘循环里会发生的一步。
- **严格对账并入 startup**：原先单列一项，但它只是 `Core.start()` 之后立刻重读同一对数，永远为真；`Core.start()` 对账不过会抛 `StartupError` 并已 FAIL，工单里的"启动流程（全撤 → 补拉成交 → 严格对账）"本来就是一项，检查数与工单一致。
- **死人开关只认"被撤"**：只有 `canceled` / 查不到算 PASS；`filled` 判 FAIL（计时没被证明）并尽力用 reduce-only IOC 平掉遗留仓位。用假场地测了 canceled / not-found / open / filled 四条分支。
- **post-only 探测不再退回 mid**：没有卖价直接 FAIL（在 mid 挂 post-only 不会交叉，正常场所会接受，原来的实现会误判）。同样用假场地测了 reject/accept/单边盘口。
- **安全护栏补全**：`require_sandbox` 同时检查 `base_url` 与 `ws_url`（WS 登录和 `cancelAllOrdersAfterPerps` 也走生产就麻烦了）；Lighter 实盘 profile 去掉 `?readonly=true` 再用（认证账户流需要 `/stream`）；`--ledger` 必须从空文件开始（复用旧账本会带着旧游标，静默漏成交）；coid 带本次运行时间戳，避免重复。
- **约定**：场地参数标注 `Venue` 协议；`_ws_tasks()` 统一两个适配器的 `start_tasks`（`LighterHedgeVenue.start_tasks` 的 `notify` 改为可选，默认 no-op）；`aiohttp` / `venue_ondo` 提到模块级，Lighter SDK 相关导入留在实盘分支。
- 测试：`tests/test_maker_live_gate.py` 14 个；全量 264 passed。真实沙盒与真实 Lighter 仍未运行（缺沙盒 key、缺资金、需本人在场）。

## 用户决定（2026-11-14）

- 跳过本工单的沙盒四项与 Lighter $10 往返，直接用**小仓位实盘**（工单 17 机制验证参数，每侧 $2k）验证真实场所行为。原因：沙盒专用 key 与两所资金都要另行准备，而实盘小仓位同样能暴露适配层问题。
- 风险与替代：`send_taker` 与成交回报路径将第一次就在实盘（$2k IOC）上跑；如果第一个周末出现适配层问题，按 7.4 停止条件暂停并复盘。工单 16 的检查项保持未勾选，工具（`live_gate.py`）保留，等有沙盒 key 时可随时补跑。

## Lighter $10 往返实跑（2026-11-20）

- SNDK（market_id=139）1 拆 8 拆股中、`status=inactive`，改用 ETH（market 0，最小名义 $10）代跑：配置副本 `.scratch/gate16/maker.eth.yaml`（仅 `hedge.market: ETH`）。主网账户 769904，抵押 $13。
- **首跑 FAIL，暴露真实缺陷**：Lighter 订单先报终态，`/api/v1/trades` 几秒后才列出成交。`Hedger._settle` 见终态即清 pending，账本未入账 → 实盘核心下一步会按原差额**重复对冲**，之后对账补记 + 迟到成交还会双记。门工具同一竞态：开仓成交未入账，平仓腿下了 0 数量 reduce-only IOC，Lighter 竟把整仓平掉。
- 修复：`Hedger._settle` 终态后须账本按该 coid 入账量追上 `filled_qty` 才结案（code-review 后改为不设超时：超窗只记 `fill_late`，绝不重发；成交始终不到则未对冲敞口走 risk L2/L3）；`live_gate._settle` 循环拉成交直到入账；门工具未入账时按场所持仓平仓而非下 0 单；`LighterHedgeVenue.place` 拒绝 qty ≤ 0。新增 `SimVenue.taker_rest_delay` 及两条回归测试；全量 342 passed。
- 复跑：6 项全 PASS（开 0.0057 @1763.22 → 平 0.0057 @1760.56，残余 0，账本 = 场所），账本 `logs/live-gate-lighter-min-20261119T204438Z.db`。两次往返合计成本约 $0.0025，账户已平。
- 仍未做：Ondo 沙盒四项（缺沙盒 key）。

## Ondo 生产 $10 门（2026-11-20，用户选择代替沙盒）

- 新增 `--gate ondo-min`（生产 key，必须 `--confirm-live`）：同沙盒流程，死人开关固定 SKIP（留给沙盒）。用 ETH-USD.P 代跑（SNDK 拆股），配置副本同上加 `maker.market: ETH-USD.P`。Ondo 生产账户 $11。
- **首跑暴露阻断级缺陷**：Hedger / Lifecycle 的 coid 带 market（`sndk1-ETH-USD.P-unwind-1`），Ondo 报 `clientOrderID_chars_invalid` 拒收 `.`。生产 `SNDK-USD.P` 同样含 `.` → **实盘所有挂单与 L3 平仓都会被拒**。修复：`venue.coid_part()` 只留字母数字与 `-`，两处生成点使用；`test_maker_core` L3 用例断言 Ondo coid 合法（修复前失败）。遗留 0.006 ETH 已手动 reduce-only IOC 平掉。
- 第二跑 post-only 项 FAIL：探测单挂在缓存卖价，卖价上跳一 tick 后正常挂住（已撤）。改为卖价 +10 bp。
- 第三跑：book / startup / post-only reject / close-target IOC 全 PASS，死人开关 SKIP。账本 `logs/live-gate-ondo-min-20261119T212209Z.db`。三次合计手续费+滑点约 $0.045，账户已平。
- 未覆盖：死人开关（需沙盒）；Hedger 对场所明确拒单（如 coid 非法）仍按 unknown 等满 `unknown_window_sec` 再重发，未区分确定性拒单。
