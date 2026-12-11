# 18: 多日前向回放复筛与 go/no-go

**What to build:** 把 2026-12-08 的单日前向筛查扩展为逐日、逐时段复筛，判断换标的 / 换时段是否出现可重复的正期望。只读离线分析，不连接账户、不下单、不改实盘配置。

**Blocked by:** None（数据已达到复测下限）

**Status:** done

## 数据与口径

- 复用 `assets/forward-2026-12-08/forward.py`：已签字的 d4、`$20/$60`、S8 校准的 v6-lag-on、Ondo 常数时钟偏移 80 ms。
- 奖励沿用 k=0、1 s 网格、每市场预算 $6,250；主口径为奖励 ×0.62、成本 ×2，同时保留成本 ×2.7 敏感性。
- ET 工作日取 `2026-12-07` 至 `2026-12-10`，共 4 天；每天拆 `night / pre / rth / after`。保留 12-06 周末段作对照，不把工作日结论外推到周末。
- 标的：`SNDK / AMD / XAG / CRCL / DRAM`；原始数据分别来自 `logs/ticks/` 与 `logs/ticks-candidates/`。
- 已核验 2026-12-07 至 12-10 的原始文件：五市场 Ondo 盘口均覆盖完整 UTC 日，最大接收间隔 2.20 分钟；两路 Lighter 均 0 次 nonce gap、0 个缺失 nonce。

## 验收

- [x] `SESSIONS` 改为按 ET 日期生成，不再只描述 12-07 一个工作日；日期与时区边界有测试或独立断言。
- [x] 每个「标的 × 日期 × 时段」输出成交数、名义额、回放净损益、模型奖励、修正后奖励/成本、修正后净额/h、前 10 分钟奖励占比。
- [x] 缺文件、覆盖断档、没挂出单与真实零成交分开标记；缺失数据不得当 0 收益纳入汇总。
- [x] 按既定门槛逐格判定：同一标的同一时段连续 ≥3 天成立、累计 ≥30 笔成交、奖励/成本（×2）≥1.5、前 10 分钟奖励占比 <40%。
- [x] 汇总同时披露成本 ×2.7 下的结果；若 DRAM RTH/盘后仍无挂单，查明原因，不把 0 挂单写成盈利。
- [x] 报告写到 `assets/forward-multi-day-2026-12-11/report.md`，明确 go/no-go 与证据限制。

## 决策边界

- **Go** 只表示值得开下一张「跨所无套利硬护栏 + 小仓位 switchback」票，不等于直接扩量或工作日上线。
- **No-go** 则不开发工作日 `SessionCalendar`、不扩量；保留原始采集，等活动规则、预算或市场结构出现实质变化再重筛。
- 当前 k 主要来自一个真实结算周，本票不能宣称完成规格 7.5 的多周校准或扩量条件。

## 参考

- 单日报告：`assets/forward-2026-12-08/report.md`
- 扫参与修正系数：`assets/sweep-2026-12-08/report.md`
- 第 6 周结算：`assets/week6-settlement-2026-12-08.md`

## 实现记录（2026-12-11）

- 完成 **85/85** 格：5 标的 ×（4 个 ET 工作日 × 4 时段 + 12-06 周末对照）。78 格 `ok`、6 格 `no_quotes`、1 格 `data_gap`；所有格 Ondo 1 s 快照覆盖率 100%，DRAM 2026-12-08 after 缺可用 Lighter 流并从聚合剔除。0 次 L2+、0 bad quote，最大对账误差 $3.22e-14。
- **仅 XAG RTH GO**：4 天经济通过、42 笔、聚合前 10 分钟占比 16.4%，x2/x2.7 净额均正。GO 仅限下一张硬护栏 + switchback 设计票，不直接扩量或上线。AMD RTH 虽连续 4 天通过，但只有 23 笔（14/0/4/5）<30；其他候选也未过全部门槛。详见 `assets/forward-multi-day-2026-12-11/report.md`。
- 复跑命令：`.venv/bin/python .scratch/ondo-lp-maker-build/assets/forward-2026-12-08/forward.py run`。机器结果：`results.json` / `summary.json` / `forward-output.txt`；85 份 SQLite 账本保留在本机，不入库。
- 旧结果回归：SNDK 2026-12-07 after 仍为 8 笔、净额 −$0.1113、奖励 $0.1085，与 12-08 单日报告一致。
- DRAM 诊断：`diagnose_dram.py` + `dram-no-quotes.json`。mid=39.525、tick=0.01 时，4 bps 目标向外取整为 39.50/39.55，实际 6.325 bps 超过 cap 4.9；最优价外一档 39.51/39.54 本为 3.795 bps。只诊断，未改策略。
- 测试：`tests/test_ondo_forward_screen.py` 15 项；scratch 脚本 mypy 通过。每个测试改为一个综合断言，覆盖 ET 跨日、缺失/断档、no_quotes vs 零成交、奖励与旧 scorer 一致、重复日拒绝、聚合集中度边界、逐格修正奖励与净额/h。
- 原始流复核：`coverage.py` → `coverage.json`，20/20 通过，最大 Ondo 接收间隔 2.2025 分钟，Lighter nonce gap / missing nonce 均 0。
- 最终全量检查：`bash scripts/check.sh` = **849 passed, 1 skipped, 19 subtests**；mypy 56 文件无错；另对 4 个 scratch 脚本单跑 mypy 无错。唯一 skip 是既有的 Ondo 沙盒凭证缺失。

### 变异证明

均先改坏、确认变红、再还原；最终 15 项全绿。29 条实测失败信息（含 session 间隙断言本身、运行时旧 scorer 断言、诊断与原始覆盖门）另存 `assets/forward-multi-day-2026-12-11/mutation-proof.json`。

| 变异点 | 改坏内容 | 期望且实际出现的失败信息（摘录） |
|---|---|---|
| `forward.py:55` | night 改用当日而非前一 ET 日 20:00 | night 起点 tuple 不等：期望 1796605200，得到 1796691600 |
| `forward.py:51` | `day <= last_day` 改 `<` | 日期列表缺 `2026-12-10` |
| `forward.py:56-57` | 09:30 改 09:31 | pre/RTH 边界 tuple 不等，期望 1796653800，得到 1796653860 |
| `forward.py:56` | pre 起点 04:00 改 04:01，制造真实间隙 | 两个日期的 adjacency 断言均 `assert False`，不是 KeyError |
| `forward.py:82` | 两侧奖励均值去掉 `/2` | 每分钟奖励字典值翻倍，不等于手算值 / 旧 scorer |
| `forward.py:101` | 前 10 分钟改成升序取最小 | 集中度 `0.0 == 0.4` / 直接零分钟用例变红 |
| `forward.py:105` | 去掉 status=ok 限制 | 连续通过天数 `4 == 2` |
| `forward.py:131` | 缺失/断档也纳入聚合 | 有效日 `4 == 3` |
| `forward.py:95` | R/C `>=1.5` 改 `>1.5` | 边界 `False is True` |
| `forward.py:140` | 聚合 top10 `<0.40` 改 `<=0.40` | 恰好 40% 时 `True is False` |
| `forward.py:139` | 连续 `>=3` 改 `>=4`；成交 `>=30` 改 `>30` | 3 天 / 30 笔边界均 `False is True` |
| `forward.py:130` | 删除重复日断言 | `DID NOT RAISE AssertionError` |
| `forward.py:135` | x2.7 错用 x2 | `2.2 == 0.8` |
| `forward.py:142` | 有效日数写 0 | `0 == 4` |
| `forward.py:138` | 聚合成交数写 0 | `0 == 40` |
| `forward.py:90` | 奖励修正系数 0.62 写 0 | 奖励、R/C、净额断言变红 |
| `forward.py:108` | 把 40% 集中度错误加回每日门 | 聚合-only 回归测试变红，防止再次改变 XAG 结论 |
| `forward.py:139` | 聚合净额 >0 改 <0 | 正收益候选 `False is True` |
| `forward.py:345` | 净额 x2 忘记除小时 | `0.55 == 0.084615…` |
| `forward.py:346` | 净额 x2.7 忘记除小时 | `0.20 == 0.030769…` |
| `forward.py:340` | 重生成报告时 daily_pass 一律写 false | 输出一致性测试变红，防止陈旧每日标记 |
| `forward.py:265` | 分钟奖励求和后乘 2 | 真实 SNDK after 重算触发 `AssertionError`（与旧 scorer 不一致） |
| `diagnose_dram.py:34` | d_cap 临时改 7 bps | `quote is None / no_valid_price` 断言变红 |
| `diagnose_dram.py:35` | 候选改成最优价外一档 | `distance > d_cap` 断言变红 |
| `diagnose_dram.py:36` | 一档替代价改成原超限候选 | `0 < alternate_distance <= d_cap` 断言变红 |
| `coverage.py:44` | 最大接收间隔从 5 分钟收紧到 1 分钟 | 已知 2.2025 分钟样本使命令 exit 1 |
| `coverage.py:45` | nonce gap 从 ==0 改 >0 | 零 gap 数据使命令 exit 1 |
| `coverage.py:42` | UTC 日起点容差从 +1 s 改 −1 s | 完整日判定使命令 exit 1 |
