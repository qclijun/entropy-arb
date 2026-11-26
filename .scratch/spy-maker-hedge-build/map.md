# 实现 SPY maker–RH 对冲执行通路到机制验证

Label: wayfinder:map

## Destination

按[决策图](../spy-maker-hedge/map.md)的规格，在 `entropy_arb/maker` 里实现 SPY「Arcus maker 实际成交后，在 Lighter RH 反向对冲」的执行通路，并通过三道门（模拟回放、沙盒与最小单、机制验证小额实盘），最终用真实小额资金完成一次完整批次：开仓 → RH 对冲 → 退出或 taker 收尾 → 周报。

终点是**一次机制验证运行**，不是可以长期跑的生产系统，也不含调参扩规模。

## Notes

- 本图是执行图，覆盖 wayfinder 的「只决策不实施」默认：票产出代码、测试与运行记录，而不是决策。决策一律回[决策图](../spy-maker-hedge/map.md)，不在这里重新讨论。
- 前置已满足（2026-11-25）：决策图全部关闭，规格见 [`docs/strategies/spy-maker-hedge-spec.md`](../../docs/strategies/spy-maker-hedge-spec.md)；执行票以规格为准。
- 每会话至多完成一张票；完成后跑相关测试并把结果写进票里。代码改动走 `code-review`，涉及公共核心的改动要说明 Ondo 行为是否变化。
- 核心扩展一律加在 `entropy_arb/maker`，不复制核心；Ondo、Lighter、模拟器现有测试必须保持全绿，任何行为变化要单独举证。
- 交易参数只有在配置齐备时才允许开仓：磨损上限、持有时限、改价参数、波动/基差阈值、加成窗口为空即拒绝开仓。
- 除人工票（账户核验、沙盒与最小单、机制验证）外，不连接账户、不下单；公开接口只读采样见[采样工具](../../tools/spy_depth_sampler.py)。
- 术语以仓库根 `GLOSSARY.md` 为准；新增实现术语即时补进去。

## Decisions so far

<!-- 本图记录执行结果，不放决策；已关闭票的答案留在票内，这里只放一行链接与产出摘要。 -->

- [合约准入补证](issues/08-admission-backfill.md)：乘数两端为 1；公司行动机制相反（Arcus 改数量、Lighter delist+按 mark 结算且不预告），Arcus 股息不付现金；RH 的 SPY 无价格带、funding 端点单位未文档化。事件窗口规则转[决策票](../spy-maker-hedge/issues/12-decide-corporate-action-window.md)。
- [决定公司行动与结算事件窗口的开仓规则](../spy-maker-hedge/issues/12-decide-corporate-action-window.md)（决策图）：已关闭，门禁实现出票 [13](issues/13-corporate-action-gate.md)。

- [账户侧只读核验](issues/09-account-readonly-verify.md)：两所签名就绪（Arcus key 绑 index 0、RH 47768）；SPY 费率 Arcus L0 0/2.25 bps、RH 0/0；两所均 cross；资金未到位，chain ID 与活动资格转 10。
- [贯穿路径：回放数据 + 账本 + 单侧 SPY 挂单](issues/01-core-tracer-replay.md)：新增纯函数 `strategy_spy.decide`、订单链不补单、`load_spy_config`/`spy-maker.example.yaml`、公开成交拉取与 `--mode spy` 回放导出；2h+ 真实样本（3,633 笔成交）回放 0 偏差，`test_spy_*.py` 与 `test_maker_*.py` 299 passed。
- [交易批次视图与序号锚点重放](issues/02-batch-view.md)：新增纯函数 `derive_batch_view` 与 `BatchViewTracker`（排序、跨批拆费、RH/资金费归属、退出四条件、锚点回退与 N 轮校验），接入 `Core` 重启恢复 `first_fill_ts`，`test_spy_*.py` 与 `test_maker_*.py` 306 passed，Ondo 行为未变。
- [SPY 策略、仅减仓门禁与核心配置化](issues/03-strategy-gate-config.md)：实现 `strategy_spy.decide` `close_qty`/`open_qty` 拆分、4 笔保守磨损与双侧独立预算预留、`RiskGate` `REDUCE_ONLY` 级别与持仓/未知单门禁、`Core` 乘数/对账容差/台北日界与活动恢复/7 级限速/`BoostWindow` 可配置化；`test_spy_*.py` 与 `test_maker_*.py` 316 passed, 1 skipped，`mypy` 0 errors，Ondo 测试未改全绿。
- [Arcus 适配层与场所契约测试套件](issues/04-arcus-adapter-contract-tests.md)：实现 `entropy_arb/maker/venue_arcus.py`（Ed25519 Scheme 1/2 签名、200/202/UNKNOWN 下单分类、202 非终态撤单、`clientId` 映射与历史回退、微秒分页重叠去重、WS `sequenceNumber` 去重与 `dead-man` 心跳，禁用改单）及共享四适配层契约套件 `tests/test_venue_contract.py`；`test_venue_contract.py` + `test_spy_*.py` + `test_maker_*.py` 346 passed, 1 skipped，`mypy` 0 errors，Ondo/Lighter/Sim 未修改。
- [RH 对冲器定案改造（LOST 先对账）](issues/05-hedge-lost-reconcile.md)：`Hedger` 在 IOC 判 LOST 后先查 RH 仓位、落 `reconcile_adjust`（`source=hedge_lost`、`coid`、`deviation`）再放行发单；部分成交等新盘口按新差额重发；按真实仓位动态 reduce-only；`LighterHedgeVenue.from_rh_env`（RH base URL/WS/chain ID 覆盖，60 笔/分）；SPY 配置新增 `rate_limit` 与 `hedge.unknown_settle_sec`；全量 434 passed, 1 skipped，Ondo/Lighter 测试未改。
- [采样参数定稿与配置落盘](issues/06-params-and-config.md)：六项采样值并入 SPY 配置并带 `provenance`；`decide` 对任一为空拒绝开仓；`boost_window` 配置段（未核实即关闭）；`unattributed_loss_usd` 入资金缩放。**加成窗口真实时段未核实**（Arcus 公开文档无活动页），待人工补。469 passed。
- [公司行动与结算事件窗口门禁](issues/13-corporate-action-gate.md)：`corporate.py` 读 Arcus `corporateActions` 与 RH 市场状态；日历缺失、过期或无效即不开仓；除息前一交易日 09:30 至除息日 10:00 ET 禁开，拆股类事件禁开到人工复核；窗口起点复用持有到期收尾；持仓中跨事件锁存 L3 `corporate_event`，对冲冻结，Arcus 减到 RH 剩余腿；RH 结算按 mark、0 费入账，Arcus 拆股记 `reconcile_adjust`（无 PnL）。494 passed。
- [模拟回放门（第一道门）](issues/07-replay-gate.md)：新增 `entropy_arb/maker/spy_gate.py`（`Harness` 每步核账本/挂单/批次/上限不变量，`SimVenue` 两所 + 场景注入成交与故障），一条命令 42 项（39 场景 + 3 单点检查）覆盖全量/分笔/重复/乱序/锚点回退/反向/撤单竞态、13 类故障与三种公司行动、风控级别迁移与恢复路径、磨损与改价门、动作优先级；RH 限频定值 `rh_per_sec` 1.0、`pause_sec` 5 s（需求峰值 58/分）；顺带修 RH 结算成交标记为 `market-settlement` 供核心锁 L3（含重启补拉路径）。497 passed，报告 `assets/replay-gate-2026-11-25.md`，**参数报告已签字（2026-11-25）**；`unknown_window_sec` 定为 300 s（选 A），5 min → L2 由回放逐帧验证。
- [运维上线准备与 preflight（人工）](issues/11-ops-go-live-prep.md)（`ready-for-human`）：新增 `entropy_arb/maker/spy_runner.py`（`preflight_spy` 10 项一条命令校验、含 `--ping-telegram` 与 `SdNotifier` `Type=notify` 看门狗、`[monitor]`/`[daily-summary]` 与重启补记）、补齐 `Core` SPY 日预算与对账 Telegram 告警（Ondo 不变）、新增 Arcus/RH 只读限频/权益/杠杆探针与 `tools/spy_depth_sampler.check_coverage`、生成 `live/config-spy.yaml`、systemd `spy-maker.service`（已演练启停重启，保持 `disabled`）与恢复清单 `docs/strategies/spy-maker-ops-runbook.md`；513 passed, 1 skipped，`mypy` 29 files 0 issues；待人工入金 ~$1k/所、调 RH 杠杆 ≥ 5x、配 Telegram 与核实 `boost_window`。
- [沙盒与最小单上线门（人工）](issues/10-sandbox-min-size-gate.md)（`done`，2026-11-27）：扩展 [`entropy_arb/maker/live_gate.py`](../../entropy_arb/maker/live_gate.py)（`rh-min`、`arcus-sandbox`/`arcus-min`、`require_arcus_testnet`）与 [`tests/test_spy_live_gate.py`](../../tests/test_spy_live_gate.py)；实盘 `rh-min`（7/7 PASS，跨越 `19:00:00Z` 整点 funding）与 `arcus-min --include-dead-man`（7/7 PASS，`0.008` 最小单 + `scheduleCancel`）全部通过，实测关闭 **U1 / U5 / U7**、确认 **RH chain ID `466324`** 与 **Arcus 5% 折扣（`213 ppm`）** 并记录 RH 积分端点（`/api/v1/livePoints/total`）；证据见 [`assets/live-gate-2026-11-27.md`](assets/live-gate-2026-11-27.md)。

## Not yet specified

- 加成窗口的真实时段与计分口径对开仓时段的约束，等[采样票](../spy-maker-hedge/issues/11-task-spy-depth-sampling.md)与补证结果再定，可能新增一张「窗口与参数落盘」票。
- RH 逐笔对冲与 60 笔/分限频冲突时的 backoff 与排队数值：07 已定优先级顺序，具体取值等回放门（07 票）内定，不单独出票。
- 机制验证之后是否要周报自动化与调参工具：终点不含扩规模，等机制验证结果再判断。


## Out of scope

- 扩规模、长期调参、把策略做成常驻生产系统。
- 多标的、多平台组合，以及改造现有只读机会扫描地图。
- Ondo 策略本身的改动；本图只做共享核心的向后兼容扩展。
- 用双腿 taker 套利替代 maker 成交后对冲。
