# 11: 模拟回放上线门（第一道门）

**What to build:** 用深度采样数据回放至少一个完整周末并注入故障，证明挂撤、对冲、风控与时间线都按规格工作，同时定下待定参数。依据规格 7.1 第 1 条。

- 注入故障：盘口 stale、私有 WS 断开、post-only 被拒、下单超时（结果不明）、Lighter 对冲失败、周日 19:45 ET 未确认对冲。
- 逐条核对第 5 节挂撤规则、6.1 逐笔对冲、6.3 各级动作与恢复。
- 产出待定参数建议值：`N_reject`、`T_backoff`、`d_min`、`d_max`、`T_min_rest`、窗口起点偏移、`t_end_buffer`、结果不明时间窗、各容差、最小改价幅度；并初校 6.3 阈值。参数值交用户审定。

**Blocked by:** 03, 04, 05, 06, 07, 08, 09, 10

**Status:** ready-for-human

- [x] 一条命令跑完整周末回放 + 全部故障场景，输出通过/失败摘要
- [x] 账本推导库存全程与模拟场所一致
- [x] 无同侧双单、周日 20:00 无裸露敞口
- [x] 待定参数建议值与依据写成报告，用户已审定（2026-11-28 签字）
- [ ] 拆股 + 改步长后的完整周末回放（最早 2026-11-30 16:00 ET 后可跑）

## 实现备注（2026-11-13）

- 新增 `entropy_arb/maker/gate.py`：一条命令跑基线 + 6 个故障场景并输出 PASS/FAIL。命令：
  `.venv/bin/python -m entropy_arb.maker.gate --config maker.example.yaml --allow-partial --json /tmp/gate.json`。
  基线检查账本/场所一致、同侧无双单、第 5 节位置规则、收窗后无挂单、周日 20:00 后无裸露；故障场景逐项断言 6.3 的动作与恢复。
- `replay.py` 增加按时间注入的 `faults` 钩子、`alert` 收集和 `Step.mid`/`quote_bps` 指标；`SimVenue` 增加 `inject_post_only_reject` / `inject_fill`（故障注入用）。
- 报告：`docs/strategies/ondo-lp-maker-replay-gate-report.md`。核心结论：7/7 场景 PASS；建议 `d_max_bps` 4.0 → 4.5（基线挂单 max 4.48 bps），`t_end_buffer_sec` 1800 → 10800（17:00 ET 收窗；17:00–20:00 占 9.7% 挂单但 21.9% Ondo 成交，改后该时段挂单/成交为 0），其余保持。
- **数据缺口**：深度从周日 05:51 ET 开始，缺周五 20:00–周六；`coverage()` 现在要求深度覆盖到周日 20:00 切换、窗口内最大深度间隔 ≤ 5 分钟，工具默认拒绝“完整周末”声明，本次用 `--allow-partial` 跑通。待采样服务积累完整周末深度后去掉该参数重跑，再请用户审定参数。
- 场景细节：`post-only-reject` 只拒买侧，断言另一侧继续挂单；`hedge-fail` 先建立一笔已对冲腿，再让第二笔 Ondo 成交的对冲失败，验证 L3 目标量匹配非零 Lighter 腿；`sunday-check` 跑到 20:00，并要求 19:45 后每一步两腿都在死区内；`coverage()` 拒绝有长间隔的假完整周末。
- 测试：`tests/test_maker_gate.py`（不变量/覆盖）、`test_maker_sim.py`（注入拒单/成交）、`test_maker_replay.py`（故障钩子）。全量 185 passed + 19 subtests。

## 24/7 采集与覆盖诊断备注（2026-11-19）

- **三路 24/7 保活（覆盖周末 + 工作日）**：
  - Ondo 20 市场分钟深度：重启并 `enable` `ondo-depth-sampler.service`（写 `logs/ondo-depth.csv`）；
  - Lighter Core SNDK 分钟顶档盘口：`tools/ondo_lp.py hedge-sample --symbol SNDK`（新增 `ondo-lighter-sampler.service`，写 `logs/lighter-book-SNDK.csv`；拆股停盘 `inactive` 时跳过并自动轮询复牌）；
  - Ondo SNDK 公开成交增量同步：`tools/ondo_lp.py trades --market SNDK-USD.P --incremental`（新增 `ondo-trades-sync.{service,timer}` 每小时运行，按成交 `id` 去重合并并保留历史 4 列数据，已从 11-12 回填至 `2026-11-18 20:36 ET` / 214,390 行）。
- **多源加载与覆盖诊断**：
  - `entropy_arb/maker/replay.py` 的 `load_hedge_book` 已兼容旧 `minutes-lighter-*.csv`、`lighter-book-*.csv` 与 `logs/xbooks/` 目录。
  - `entropy_arb/maker/gate.py` 新增 `--coverage`（输出周末是否完整及工作日 RTH/盘外分钟数与 >5m 断档）、`--require-full`、`--weekend {auto,first,latest}` 及 `--depth` / `--trades` / `--hedge-book` 覆盖选项；不修改 `maker.example.yaml`。
- **当前状态**：`gate.py --allow-partial` 7/7 场景仍 PASS；因 Sandisk 1 拆 8 拆股（Lighter `SNDK` 当前 `inactive`，Ondo 今晚 20:00 ET 暂停至明早复牌），预计 **2026-11-23 16:00 ET（北京时间 11-24 05:00）** 攒齐首个完整周末三路数据，届时跑 `--hedge-book logs/lighter-book-SNDK.csv`（去掉 `--allow-partial`）完成最终验收并审定参数。

## 签字与拆股后重跑（2026-11-28）

- **用户签字**：报告参数表全部按建议执行（`d_max_bps` 4.5、`t_end_buffer_sec` 10800 即周日 17:00 ET 收窗，其余保持；`N_reject`/`T_backoff` 为未校准占位，签字接受）。已写入 `live/config-maker.yaml`、规格参数表与回放门报告；`maker.example.yaml` 未改（回放/测试基线）。
- **拆股后重跑**（`live/config-maker.yaml`，`--weekend latest --allow-partial`，周末 11-20 20:05 ET → 11-23 16:00 ET，结果 `assets/gate-postsplit-1120.json`）：**5/7 FAIL**，基线 15828 步 0 挂单。原因不是代码：那个周末 Ondo SNDK 步长仍是 0.1（mid ≈ $80，一档约 12 bps，实测平均价差 12–16 bps），规则"不当最优价 + 距 mid ≤ d_cap 4.5 bps"无解，0 挂单是正确行为。另有 9.8 h 采样断档（11-20 21:19 → 11-21 07:08 ET）。
- Ondo 约在 11-24/25 把 SNDK 步长改为 0.01（11-25 起平均价差 4–5 bps，11-28 公开 `/v1/markets` 确认 `quoteIncrement=0.01`）。**目前没有任何 0.01 步长的周末数据**；第一个是 11-27 20:00 ET 开始的这个周末，结束后（11-30 16:00 ET = 北京 12-01 05:00）用同一命令去掉 `--allow-partial` 重跑：
  `.venv/bin/python -m entropy_arb.maker.gate --config live/config-maker.yaml --depth $PWD/logs/ondo-depth.csv --trades $PWD/logs/ondo-trades-SNDK.csv --hedge-book $PWD/logs/lighter-book-SNDK.csv --weekend latest`
  （live 配置的 `replay.*` 相对 `live/` 解析，必须显式传绝对路径。）

## 拆股后全量数据回放（2026-11-28，用户要求不限周末）

- 工具：`assets/session_gate.py`（scratch，不入库代码）把任意时段映射成"伪周末"（open→switch 当周五 20:00→周日 20:00，switch 次日当周一），复用 `gate.build_scenarios` 全部 7 个场景；数据用拆股后的 `logs/ondo-depth.csv` / `ondo-trades-SNDK.csv` / `lighter-book-SNDK.csv`（Lighter 新市场），奖励 schedule 取 11-28 公开接口（`assets/ondo-rewards-schedule-2026-11-28.json`）。**更正**：上一节的重跑用了 live 配置的 `t_stale_book_sec: 5`，分钟级深度下盘口恒为过期，结论作废；本节全部用 90 s。
- **11-20 周末（步长 0.1）**：90 s 下仍 0 挂单 → 确认是步长 0.1 所致（价差 12–16 bps，规则无解），不是代码问题。
- **步长 0.01 段（11-24 18:30 ET → 11-26 20:00 切换，11-27 当周一平仓；含感恩节）**：覆盖 full。
  - 基线 FAIL：开窗 1.5 h 后 L2 `unhedged`（$303 > $150 超 10 s），L2 需人工恢复 → 余下 45 h 不挂单。根因：11-25 01:00 UTC 该分钟 Lighter 价差 11.7 bps（中位 2.7、p99 6.7，>10 bps 仅 0.07% 分钟），对冲 IOC 限价 mid+5 bps 未成交；对冲器按设计等"新盘口"再试，回放 Lighter 盘口一分钟一行 → 49 s 敞口。实盘盘口亚秒级，多半自愈；但 L2 一次即锁死整个周末是真实运营风险。
  - 诊断（`--set risk.unhedged_alarm_usd=1e9`，`assets/diag3.py`）：基线 PASS；窗口内 39.2% 时间有挂单，2415 张挂单、1847 笔 Ondo 成交、1162 次对冲；距 mid p50 3.89 / max 4.44 bps（d_cap 4.5 内）；>$150 未对冲 >10 s 全程仅上面那 1 次；L1 `vol` 占 34%、`basis` 占 26%（工作日 SNDK 波动大，周末预计更低）。最大 Ondo 持仓按当时 mid 计 $1004（上限 $900 按挂单价折算成数量，期间 SNDK 涨约 16%，属设计口径）。
  - 故障场景：`hedge-fail`、`sunday-check`、`unknown-place`、`stale-book`、`push-down` 在不落入 L1 的锚点下 PASS（open 改 11-25 04:00 复跑）。`post-only-reject` 两次 FAIL 均为场景切片问题：一次锚点落在 5.5 min vol L1 内只来得及 2 次拒单；另一次 6 次拒单后买侧退避、卖侧持续挂单（行为正确），但退避在 10:05:00 到期而切片 10:04:57 结束，"退避后恢复"无数据可查。`gate.py` 未改。
- 结论：拆股 + 0.01 步长下挂撤、对冲、收窗、平仓机制按规格工作；阻断级问题只有"单次宽价差 → L2 锁死"在分钟级回放里会出现。待真实周末（11-27 起）数据再用 `gate.py --weekend latest` 正式复核。

## 对冲定价与回放 1 s tick 修正（2026-11-28）

- **对冲 IOC 改对手价锚点**（用户同意）：`Hedger(max_slip_bps=...)` 设了就按 对手价 ± `slip_bps`、封顶 mid ± `max_slip_bps`；maker 配置 `hedge.slip_bps: 2`、新增必填 `hedge.max_slip_bps: 25`（`maker.example.yaml`、`live/config-maker.yaml`）。只接到 maker `Core.hedger` 与 `live_gate` 的 Lighter 门；SPY（schema 无该键）与 L3 unwinder 仍是 mid ± slip。规格第 6.1 节规则 4、参数表与规划票 07 已同步。测试：`test_maker_hedge.py` 宽价差可成交 / 封顶不成交。
- **回放补 1 s tick**：`Core.step` 里风控先于对冲评估；实盘 runner 每秒 tick 会在对冲后重读并清掉 `unhedged` 计时，回放只在行情事件上 step，计时会一直挂到下一笔成交（20 s 后）→ 误报 L2。`replay.py` 在账本 / 场所持仓变化的 step 之后、下一事件晚于 1 s 时补一步 `ts+1`。回归测试 `test_maker_replay.py::test_a_hedged_fill_does_not_arm_the_unhedged_timer_for_the_next_one`（去掉修复即失败）。
- **重跑（真实 L2 规则，无诊断覆盖）**：步长 0.01 段基线 **PASS**（2415 挂单 / 1847 Ondo 成交 / 1164 对冲，距 mid p50 3.89 / max 4.44 bps，final L0）；`post-only-reject` 仍是切片问题（见上节），其余 5 个故障场景 PASS。结果 `assets/gate-tick001-1124-v3.{txt,json}`。
