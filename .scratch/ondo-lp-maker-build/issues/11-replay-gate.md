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
- [ ] 待定参数建议值与依据写成报告，用户已审定（报告已出，待签字；完整周末深度数据仍缺）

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
