# 07: 门槛工具：1s 回测分时段报告与纸面对照

**What to build:** ① 1s 回测报告：`tools/xbacktest.py --data logs/xbooks-1s` 在 lag 1/2/3/5 下的结果，并按美股交易时段（arcus `regularTradingHours` 04:00–20:00 America/New_York）/ 非交易时段拆分；同时统计 lighter 在信号后 0.3–1s 的盘口能否在 3bp 上限内成交（未成交率）。② 纸面对照：同期纸面账本 vs 1s 回测的轮数、$/天、逐轮对齐，扣资金费。

**Blocked by:** 01, 03, 08

**Status:** done

- [x] 报告写到 `.scratch/cross-live/assets/`，给出门槛 ① 是否通过与建议冻结参数
- [x] 纸面对照脚本可重复运行，输出门槛 ② 的判定

## 实现记录（2026-12-02）

- `entropy_arb/cross/gate.py`（纯函数，纳入 mypy）：`in_rth`（arcus regularTradingHours 04:00–20:00 纽约、周一到周五，按开仓时刻归时段）、`round_funding`（t_in ≤ 整点 < t_out 的每个小时结算，A 持 side、B 反向，正费率多头付，按每腿名义）、`first_leg_fills`（信号拍深度价 + 3bp 上限，与 `execute.Executor` 一致；看 1s 后盘口能否全成；还持有的 open 轮不计平仓单）、`match_rounds`（同方向、开仓相差 ≤ tol 秒，取最近、每个回放轮只配一次）、`gate1` / `gate2`。
- `tools/xgate.py replay`：从 `logs/xbooks-1s` 读盘口，按 lag × 入场 × 时段（全部 / 美股时段 / 非交易时段）输出轮数、毛收益、资金费、净收益与净 $/天，再加先手腿未成率和逐入场的门槛 ① 判定。资金费在线拉：arcus `GET /v1/fundingRates?market=ANT-USD`（公开接口、全量历史、µs 时间戳；分页时报错退出），lighter 复用 `tools/venue_costs.lighter_funding`。
- `tools/xgate.py paper --ledger logs/xlive/ANT.sqlite [--rounds]`：账本里每次纸面运行（start..stop；没有 stop 就到最后一条事件）各自用自己的 `params` / `entry_bps` / `fee_rt_bps` 回放同一时间段（从开跑后第一拍起空仓，中枢用开跑前的 window 预热），去掉回放结束时仍持有的轮，逐轮配对；两边都扣资金费，最后输出门槛 ② 判定（≥ 3 天，纸面净 $/天 > 0，且与回放相差 ±50% 以内）。
- 验收：
  - 门槛 ① 报告：[`assets/gate1-report-20261202.md`](../assets/gate1-report-20261202.md)（完整表 [`assets/xgate-replay-20261202.md`](../assets/xgate-replay-20261202.md)）。**未通过**：lag 1 下入场 5–20bp 净收益为负，25bp +$1.38 但只有 8 轮；亏损全在美股时段（入场 ≥ 15bp 时非交易时段 0 轮）；lighter 3bp 上限 1s 后未成率：开仓 22–29%，平仓 17–24%。建议不冻结参数。
  - 纸面对照可重复运行：`ANT-entry2-test.sqlite`（12-01 18:59–19:29 UTC，entry 2）纸面 11 轮 −$1.87 vs 回放 11 轮 −$2.13，10 轮配上（9 轮同秒）；`ANT.sqlite` 两次 entry 15 运行都是 0 轮，与回放一致。门槛 ② 需要 ≥ 3 天纸面运行（归 06 / 手动），目前判定 fail（天数不够）。
  - 测试：`tests/test_cross_gate.py` 6 条，用手算的例子覆盖纽约时区、夏令时、周末、资金费方向与整点边界、先手腿买卖方向与 3bp 边界、配对取最近且不重复、两道门槛的边界。
- 变异证明（`entropy_arb/cross/gate.py`，逐条改坏后还原；跑时设 `PYTHONDONTWRITEBYTECODE=1`，否则同大小、同一秒写回的文件会让 pytest 用旧 .pyc，误报存活）：
  - `in_rth`：M1 `weekday() < 5`→`<= 5`、M2 `< RTH[1]`→`<=` → `test_regular_trading_hours_are_4_to_20_new_york_on_weekdays`。
  - `round_funding`：M3 平仓整点也收（`t_out + 1`）、M4 开仓前的整点也收（向下取整）、M5 A/B 费率反号 → `test_a_round_collects_funding_on_each_hour_it_holds_both_legs`（该测试的诱饵费率最初两腿相同、互相抵消，M3/M4 存活；改为两腿不同后变红）。
  - `first_leg_fills`：M6 买卖方向反、M7 仍持有的轮也算平仓单、M8 看发单拍而不是 1s 后 → `test_the_first_leg_fills_when_the_book_a_second_later_is_within_the_cap`。
  - `match_rounds`：M9 回放轮可重复配、M10 取第一个而不是最近 → `test_paper_rounds_pair_with_the_nearest_same_side_replay_round_once`。
  - `gate1`：M11 `>= 50`→`> 50`、M12 `> 0`→`>= 0`；`gate2`：M13 `>= 3`→`> 3`、M14 `<=`→`<`、M15 去掉纸面为正 → 两条门槛测试。
- 评审后修正：回放预热按 `since - window` 选天（纸面运行开在 00:00–02:00 UTC 时，以前中枢会少预热）；3bp 改用 `execute.Executor.FIRST_CAP_BPS`；先手上限的参照是发单拍（即回放成交拍 t_in / t_out）的深度价，与 `Trader._tick` 一致——评审说"晚一拍"，核对代码后确认不是错误。
- 局限：资金费按名义计、缺失小时记 0（会打 warning）；不扣休市日；先手成交只看 1s 采样、不模拟部分成交量；arcus 资金费接口不分页，历史超过一页时脚本会报错退出。
