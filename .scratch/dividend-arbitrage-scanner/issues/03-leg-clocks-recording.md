# 03 · 逐腿时钟、截止与录制名单交接

**Status:** done

Status: done

**Blocked by:** 02

## 规格

[完整规范](../../../docs/strategies/dividend-arbitrage-scanner-spec.md) §2 后半、§3.2。验收 T04、T05。消费 02 的事件/规则契约。

## 交付目标

- 逐腿时间：每腿维护增仓限制区间、持仓资格快照、常规结算序列、特殊结算、停复牌、指数切换、观察到的解锁时间；保留原始时区并转 UTC，交易日历处理节假日与夏令时；区间左闭右开；除息日、美股开盘、场所结算分列，禁止用美股开盘统一倒计时。
- 有效截止：对每个连续可增仓区间取两腿允许开仓且满足资格条件的交集，最早限制/资格截止减配置安全余量；显示原截止、余量与剩余秒数；截止时刻立即停新候选；复牌后已失去资格不恢复开仓提示。迟到定版（截止后到达）开仓提示为零（T05 EWY 样例：00:00:44 定版/00:30 只减仓/01:00 结算，零余量窗口 ≤1,756 秒；00:31 到达则为零）。
- 录制名单：默认最早相关场所在事件时点前 72 小时开始，时点未明按发行方除息交易日当地零点保守预录；晚发现立即启动并标缺失时段；持续至结算、复牌及退出观察结束，异常未解锁按超时配置标记缺口；多事件共享订阅时最后一项需求结束才移除。
- 交接确认：复用 xcollect 发现/别名/订阅清单，显式指定完整场所集合（首条路径同时 hl + binance，再核对 hl-io、hl-xyz、binance 原生市场）；仅 CEX 时报告缺两条 HL 腿（T04）；录制端确认已加载版本、实际订阅与首个有效双边报价，未生效/切换中断告警；独立采集数据不得覆盖现有录制。名单增删后可见实际订阅变化。

## 验收清单

- [x] T04、T05 场景测试全绿（含 OKX 00:58 停牌、夏令时、复牌已失资格）。
- [x] 变异证明记录在案；`scripts/check.sh` 通过。

## Answer

新增纯模块 `entropy_arb/cross/dividend_recording.py`（无 I/O、无服务控制、
不改 xcollect/store 采集行为），供 04/05 消费：

- 时钟类型：`UtcInterval`（[start,end) UTC 秒，保留原始 tz 与墙上时间原文）、
  `interval_from_local`/`ts_from_local`/`local_midnight_ts`（ZoneInfo 构造，
  夏令时由 zoneinfo 处理；复用 maker `prev_trading_day` 的日历构造模式，
  不用 `dividend_window` 固定时段与 `gate.in_rth`/`h1` 固定 EST 捷径）；
  `LegClock` 分列增仓禁止区间、停牌区间、持仓资格区间+快照时刻/核验/证据
  过期、常规结算序列、特殊结算、除息时刻、美股开盘、指数切换与观察到的
  解锁时刻——除息日/美股开盘/场所结算互不决定截止。
- 有效截止：`openable_intervals` 取两腿资格区间交集、裁剪到 horizon、减去
  两侧增仓禁止与停牌区间；`effective_deadline` 找含定版到达时刻（或其后
  首个）的连续窗口，原截止为窗口右端，减配置安全余量得有效截止，输出
  `seconds_left`/`seconds_after_arrival`/`openable`/原因。截止时刻（右开）
  立即停提示；定版迟于有效截止到达提示为零；资格未知显式
  `eligibility_unknown:<market>`；复牌后资格区间已结束不恢复提示。
- 录制计划：`RecordingRequest`/`build_recording_plan`/`RecordingConfig`
  （默认提前 72h、解锁超时 3600s，均可配且带版本摘要）。时点未知按发行方
  除息日当地零点保守起录；晚发现立即起录并标 `LATE_DISCOVERY` 缺口；
  预期解锁未观察且超过超时标 `TIMEOUT_UNLOCK` 缺口并延长录制；共享订阅
  按市场聚合、结束时刻取最后需求（`subscription_refcount_at`/`active_subscriptions`
  在最后一项需求结束前不移除）。计划版本为需求+完整场所集合+配置的摘要，
  增删需求即变版本。
- 交接确认：`check_required_markets` 对完整场所集合逐一核对（首条路径
  `first_path_required_market_ids` = binance + hl-io + hl-xyz，默认发现不含
  CEX 的陷阱由此显式化：仅 CEX 时报缺两条 HL 腿 `MISSING_MARKET`）；
  `handoff_status` 按计划版本、实际订阅与首个有效双边报价逐市场确认——
  版本匹配+已订阅+已有首报价三者齐备才 `confirmed`，旧版本加载为
  `HOT_UPDATE_FAILED`（含缺失/额外订阅可见），无报价为
  `AWAITING_FIRST_VALID_QUOTE`。

规格歧义的裁决：(1) 连续窗口以 horizon 为界、候选窗口取「含定版到达或其后
首个」，`seconds_after_arrival` 独立于评估时刻报告，迟到定版场景以零提示
表达；(2) 录制结束时刻由调用方按「结算/复牌+退出观察」注入（`end_ts`），
本票只做缺口标记与延展（超时未解锁时延到当前评估时刻）；(3) 72h 起点以
「最早相关场所事件时点」为单个注入的 `event_instant_ts`，多腿多时点在
生成请求时已取最早。

### 变异证明（CODING_STANDARDS.md）

每项改一行、跑对应测试确认红、还原后全绿（15 passed）。文件均为
`entropy_arb/cross/dividend_recording.py`：

| 变异 | 位置 | 红的断言 |
|---|---|---|
| 禁止/停牌区间不减（`cuts = ()`） | :176 | T05 `seconds_after_arrival == 1756`（得 3556） |
| 安全余量不减（`effective = original`） | :238 | T05 `effective_deadline_ts == 00:29` / `seconds_left == 1696` |
| 定版到达门忽略（`arrival = evaluated_ts`） | :209 | T05 00:31 到达场景 `seconds_after_arrival == 0` |
| 资格交集忽略（窗口 = horizon） | :175 | T05 复牌后 `after.openable is False` |
| `ts_from_local` 改固定 EST-5 | :75 | T05 夏令时 23h 日间距断言 |
| 必需场所检查恒空 | :290 | T04 `missing == (hl-io.EWY, hl-xyz.EWY)` |
| 确认去掉首报价要求 | :510 | T04 无报价时 `status == "AWAITING_FIRST_VALID_QUOTE"` |
| 版本相等检查去掉 | :495 | T04 `status == "HOT_UPDATE_FAILED"` |
| 晚发现标记恒 False | :379 | T04 `LATE_DISCOVERY` 缺口区间断言 |
| 共享订阅结束取 min 而非 max | :408 | T04 11:00 时刻 `refcount == 1` / 订阅仍在 |
| 超时缺口条件加 10^12 | :388 | T04 `TIMEOUT_UNLOCK` 缺口区间断言 |

### 验证

- `tests/test_dividend_recording.py`：15 tests（T05 八个、T04 七个），全绿。
- `scripts/check.sh`：全量 911 passed / 3 skipped，mypy 61 files clean
  （含新增 `entropy_arb/cross/dividend_recording.py`，已加进 mypy 枚举）。
  注：worktree 缺主检出未入库的 `.scratch/ondo-lp-maker-build/assets/sweep-2026-12-08`，
  验证时临时软链该目录与 `.venv`，提交前已移除；与本票无关，是 02 已知环境怪癖。
