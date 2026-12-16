# 04 · 分档可匹配容量、往返现金流与压力情景

**Status:** done

Status: ready-for-agent

**Blocked by:** 02, 03

## 规格

[完整规范](../../../docs/strategies/dividend-arbitrage-scanner-spec.md) §4后半、§5。验收 T06、T07、T08。消费 02 的准入/补偿规则与 03 的资格/截止。

## 交付目标

- 分档容量：默认规模 500/2,000/5,000/10,000/25,000 美元（可配置）；逐档买入金额定目标份数、对齐两腿经济乘数/步长/最低名义；多腿吃卖盘、空腿吃买盘，退出互换；同底层份数算两腿 VWAP；报告目标/可配平份数/实际可匹配容量/限制腿/实际档数/截断/报价年龄。目标档不足不能以缩量通过，较小档独立评估；触带只标风险不拒绝（T06）。深度不足、深度未知、禁止增仓用不同原因。
- 新鲜度：同步采样查双腿年龄、时间差、所用档位新鲜度；HL 第六档起慢流无法证明新鲜则不计入确认容量；缺行/无效年龄/单边/过期/截断/重复旧快照不能推断可成交，禁止累加不同时间挂量。
- 往返现金流（每份、统一计价币种）：开仓净价差、净补偿（按资格与组成折算；特殊资金费只入净补偿并按流水类型+标识去重，重复特殊流水结果不变；同秒附近常规结算不能被吞）、常规资金费净额（逐腿逐结算点有符号累计、含临时变频/延期跨点、来源与限制可查；禁止用历史累计费率当未来上限）、预计退出净价差、其余增量成本、往返净收益与收益率。T07 算例必须复现：139.69/128.69 入场、120.86/121.08 退出、多腿特殊补偿 16.0816、常规收入 0.02777、空腿支出 0.695、四笔手续费 0.24267 → 3.95170（误差 ≤1e-5）。未知费用不静默置零；开仓净价差可负。
- 压力情景：冻结预计退出时刻与价差估计依据；基准用历史正常区间+同规模退出成本，无可靠退出依据则降级；压力至少含多腿少补、空腿多付、解锁延迟跨下一期资金费（只加一次成本）、退出价差恶化；输出组合压力结果与盈亏平衡退出价差。逐腿保证金压力检查，缺失输入账户承受能力为 UNKNOWN。

## 验收清单

- [ ] T06、T07、T08 场景测试全绿。
- [ ] 变异证明记录在案；`scripts/check.sh` 通过。

## Answer

新增 `entropy_arb/cross/dividend_books.py`（`LegQuote`/`TierCapacity`/`tier_capacities`/`exit_walk`：逐档目标份数按多腿买一金额定、双腿步长对齐下取整、多腿吃卖盘/空腿吃买盘、退出互换；HL 确认容量只走 `fast_levels` 前五档，慢流深度只进 `degraded_*`；触带只标 `TOUCH_BAND_RISK`；深度不足/未知/禁止增仓/陈旧/交叉/重放旧快照/准入拒绝/步长不对齐为互异 reason；每档独立评估，缩量不通过）与 `entropy_arb/cross/dividend_funding.py`（`FundingPoint`/`PredictedRate`/`SpecialFundingEntry`/`ExitEvidence`/`StressAssumptions`/`MarginPressureInput`/`RoundTripInputs`/`ScoreBreakdown`/`round_trip_breakdown`/`regular_funding_net`/`extra_funding_between`/`dedupe_special`：开仓净价差、净补偿=02 `net_compensation`+去重后特殊资金费（键 `(venue,kind,settlement_id)`，同秒常规结算不吞）、逐结算点常规资金费、预计退出价差、其余增量成本、往返/收益率/总额、盈亏平衡退出价差、四压力情景（多腿少补/空腿多付/延迟解锁跨点只加一次/退出恶化）、逐腿保证金压力（缺失=UNKNOWN）；未知费用/费率/FX 一律 None 显式降级，不静默置零）。`DividendConfig` 新增 `scan_tiers_usd`（500/2000/5000/10000/25000）、`max_quote_age_ms`、`max_leg_skew_ms`、`min_base_yield`。两模块已加进 `scripts/check.sh` mypy 枚举。无告警状态机/评估入口/门禁输出（05 的 `ScoreBreakdown` 形状已备）。

### 变异证明（CODING_STANDARDS.md）

每项改一行（fee 一项为守卫+计算的同行为变异）、跑对应测试确认红、还原后全绿（31 passed）：

| 变异 | 位置 | 红的断言 |
|---|---|---|
| `_confirmed` 返回全部档位（HL 慢流计入确认） | dividend_books.py:228 | T06 `matched_qty == 10.0`（确认容量虚增） |
| 陈旧门限 ×1000 | dividend_books.py:194 | T06 `reason == "STALE"` |
| `passed = matched > 0`（缩量通过） | dividend_books.py:367 | T06 大档 `passed is False` |
| `_floor_common` 原样返回（不对齐步长） | dividend_books.py:169 | T06 小档 `STEP_OR_MIN_NOTIONAL_MISALIGNED` |
| 禁增仓检查改 `if False` | dividend_books.py:293 | T06 `reason == "INCREASE_BANNED"` |
| 触带改为拒绝全档 | dividend_books.py:327 | T06 小档 `passed is True` |
| 资金费符号翻转 | dividend_funding.py:99 | T07 `round_trip ≈ 3.95170` |
| `dedupe_special` 不去重直接返回 | dividend_funding.py:168 | T07 重复特殊流水 `net_compensation == 16.0816` |
| 未知开仓费静默按 0（去守卫、`(fee or 0.0)` 计算） | dividend_funding.py:391 | T07 未知费 `round_trip_per_share is None` 且 `degraded is True` |
| 延迟解锁窗口终点改回基准退出（不跨点） | dividend_funding.py:232 | T08 延迟情景 `delta == -0.50` |
| `exit_reliable` 恒 True | dividend_funding.py:414 | T08 缺退出证据 `degraded is True` |
| 删除 `stress_total > 0` 门 | dividend_funding.py:500 | T08 压力转负 `upgradeable is False` |

注：fee 变异初版只改了守卫 `else` 分支内的表达式（不可达改动，rc=0 不红属变异无效而非断言缺失）；已按上表守卫+计算的同行为变异复证 rc=1 红。

### 验证

- `tests/test_dividend_books.py`（T06，18）+ `tests/test_dividend_funding.py`（T07/T08，13）：31 passed。T07 复现 3.95170（误差 ≤1e-5，组件逐项断言）。
- `scripts/check.sh`：942 passed / 3 skipped，mypy 63 files clean（两新模块已入枚举）。worktree 需临时 symlink 主仓 `.venv`/`.scratch` assets 才能全量收集（`reward` 模块在主仓 assets），验证后已移除、不入提交。
