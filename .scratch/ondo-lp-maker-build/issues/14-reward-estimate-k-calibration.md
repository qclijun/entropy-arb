# 14: 奖励份额估算与周二 k 校准

**What to build:** 每周二拿到实得 `makerUSDC` 后，一条命令算出本周 k 的可行区间、多周交集与建议 `d_target`。依据规格 7.3。

- 复用 `tools/ondo_lp.py` 的 `simulate` / `band_depth` 作初版；k 作为显式区间假设。
- 输入：该周每分钟深度快照 + 账本中我方同时刻挂单；对一组 k（如 0.5–5）回算模拟奖励。
- 实得落在哪些 k 的模拟值之间即本周可行区间；多周取交集；交集为空时明确报告"计分假设错误"。
- 实得奖励：认证接口 `/v1/rewards/v2/history` 能用就自动拉，否则手工录入。
- 只读，失败不影响交易。

**Blocked by:** 01

**Status:** ready-for-human

- [x] 用合成数据（已知 k）能反推出包含真值的区间
- [x] 多周交集与空交集两种情况有测试
- [x] 输出"实得 / 模拟（当前 k 假设）"比值

## 实现备注（2026-11-14）

- **一条命令**（只读，不碰交易核心）：
  `.venv/bin/python -m entropy_arb.maker.rewards --config maker.example.yaml --week 2026-11-03 --actual 12.5`
  输出：每周"实得 / 模拟（当前 k 假设）"比值、本周 k 可行区间、多周交集、按 k 中点回算的 `d_target` 曲线与建议值；`--json` 落盘；没有交集时 exit 2。
- 新增 `entropy_arb/maker/rewards.py`：计分模型按规格 2 —— 每个市场预算先按买/卖各半，再按 0–5/5–10/10–25 bps 分 85%/10%/5%；带内 `分数 = Σ 名义额 × e^(−k×距离)`，份额 = 我方分数 /（我方+他人）。深度采样只给分桶名义额，他人深度按桶中点距离计分（`BIN_DIST`），我方挂单用账本里的真实价格算距离。
- `band_depth` 增加可选 `(start, end)`，报告里的 0–5 bps 竞争深度中位数按**该周**过滤（原先只有全文件值）；深度 CSV 列定义仍由测试与 `tools/ondo_lp.COLS`、`gate.BINS` 对齐。
- **我方挂单从采样深度里剔除**（`competitor_depth`）：公开 depth 接口包含我方自己的挂单，不剔除会变成和自己竞争（周末 $5k 对 ~$194k 深度约 2.5% 偏差）。`d_target` what-if 剔除的是实际挂单、不是假设挂单。
- 周对齐按奖励周 = **周二 00:00 UTC 至下周二 00:00 UTC**（schedule API 的 `weekStartUnix` 1793664000 = 2026-11-03 周二），与"每周二公布"一致。
- 挂单时间轴从账本推导：`intent(place)` → `order_final`，成交按 fill ts 递减剩余量；IOC 对冲单不计，reduce-only 平仓单计入；没有 `order_final` 的（崩溃）算到盘末。
- 区间算法：k 网格（默认 0–5，步长 0.25，含 0 = 研究里"带内各距离同分"的假设）逐对相邻点判断实得是否落在两模拟值之间，取所有跨越点的并集；实得在整条曲线范围之外时明确报"该网格上没有 k 能复现实得"。多周取交集（按区间集合求交），空交集报"计分假设错误"并列出各周区间。
- 实得奖励：`OndoRest.reward_history()` 拉 `/v1/rewards/v2/history`（GET，HMAC 签名，只读）。**2026-11-14 实测确认**容器形状 `{"result": {"totalUSDC": "0", "weeks": []}}`（fixture `tests/fixtures/ondo-rewards-history-empty.json`）；该账户尚无奖励周，周条目的字段名仍未知，`parse_history()` 兼容多种拼写，坏行跳过。默认走生产 host（沙盒没有奖励周），`--actual` / `--actuals` 手工录入仍可用；自动拉取失败只提示手工录入，不影响交易。
- **按周平均，不是按样本平均**：奖励是整周每分钟的时间平均，所以分母固定为 `WEEK_MINUTES = 10080`；某分钟没有深度快照（或没有挂单）记 0 份额。数据只覆盖部分时段时结果是**下界**，报告会打印 `sampled N/10080 min` 并明确警告（回放数据只有周日约 1/3 天时，`ratio` 会从 0.35 变成 ~1.5 量级，k 区间也随之变化）。
- 区间是**区间集合**（`feasible_intervals` / `intersect`），不是包络：`e^(−k·d)` 曲线通常单调但可以非单调，包络会把两段可行域之间的不可行段也算进去，从而让"多周交集为空"的结论失灵。报告按 `[a, b] ∪ [c, d]` 打印，JSON 里是 `intervals`。
- 份额上下界：报告每周打印该周可行 k 范围内的模拟奖励区间（及占市场预算比例），`--json` 里有整条 k 曲线，对应规格 3.1 的"估算份额及上下界"。
- 预算：默认按 `replay.schedule_json` 里覆盖该周的 `makerPoolUSDC / eligible_count`。池子逐周变；`eligible_count` 只有当前配置一个值（schedule 不按市场拆），所以历史周的预算精度取决于当时是否同样 20 个市场。缺失时回退 `window.min_weekly_budget_usd`；`--market-budget` 可覆盖。该扫描已抽成 `window.weekly_budget()`，`eligibility()` 与校准共用。
- 已知偏差（报告会警告，不静默）：采样行的 `mid` 是最优买卖价中点、**包含我方挂单**。规格规则 2 要求我方挂单不成为最优价，所以正常情况下偏差为零；若某分钟我方挂单价距 mid 小于半个价差（说明自己成了 touch），`Sim.touch_minutes` 会计数并提示该处距离被低估。
- `d_target` 建议：在 k 区间中点下，把每周实际挂单换成"同侧、`size_usd`、距离 = 候选 d"重算周奖励，取**奖励损失不超过 `--d-slack`（默认 10%）的最宽 d**。只按奖励算，不含 markout/成交率，报告里已写明；区间为空时不给建议。
- 复用 `tools/ondo_lp.py`：深度 CSV 列定义、`band_depth()`（加了可选 `(start, end)`，报告里按周取 0–5 bps 竞争深度中位数作背景）与 `bin_book` 的分桶口径直接复用；列一致性有测试守住。`simulate()` 是成交/markout 模拟，与奖励份额是两件事，未复用。
- 测试：`tests/test_maker_rewards.py` 24 个（另有 `test_maker_window.py::test_weekly_budget_is_none_outside_a_scheduled_week`、`test_ondo_lp.py::test_band_depth_limits_to_the_requested_window`）—— 手算份额、k/距离单调、未挂单快照/缺采样分钟计 0 份额（下界）、**合成周（已知 k）反推区间包含真值**、多周交集收窄、**空交集报计分假设错误**、区间集合的断点与交集、`d_target` 只奖励口径、what-if 剔除实际挂单、账本挂单时间轴、深度按市场/周过滤、`band_depth` 按周过滤、奖励历史解析（含真实 fixture）、CLI 一条命令端到端。
- 未做/待人工：没有真实奖励周，`ratio` 与区间只跑过回放账本（示例：`--week 2026-11-03 --actual 2.8` → ratio 0.35、k ∈ [2.75, 3]；回放深度只覆盖周日约 2224/10080 分钟，报告会标“下界”）；回放账本里那周的挂单是 gate 回放生成的，不是真实挂单。`k` 与 `d_target` 的最终取值由用户审定后写回配置。
