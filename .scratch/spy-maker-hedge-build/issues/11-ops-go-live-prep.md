# 11: 运维上线准备与 preflight（人工）

**What to build:** 把机制验证运行所需的部署、告警、监控与资金准备一次做完。

- systemd 部署：maker 进程与看门狗；开机自启；日志与账本路径固定。
- Telegram 告警：L2、L3、HALT、对账不一致、预算耗尽。
- 监控：采样与进程缺口（`tools/spy_depth_sampler.py coverage` 口径）、限频余量、盘口新鲜度。
- 资金：两所各约 $1,000；保证金比例门禁 60%。
- preflight 一条命令：准入记录版本与采样时点、盘口新鲜、dead-man、限频、时钟同步、账本可写、配置 hash 与 commit。

**Blocked by:** 07

**Status:** ready-for-human

- [ ] 服务、告警、监控可用，演练一次重启流程（systemd `spy-maker.service` 与重启闭环已演练；待 `.env` 配好 `TELEGRAM_*` 验通推送后合上）
- [x] preflight 一条命令输出通过/失败
- [ ] 两所资金到位且不互抵（待人工入金与调整 RH 杠杆 ≥ 5x）
- [x] 人工恢复步骤写成可执行清单

## 实现备注（2026-11-26）

### 实现与接线

- **[`entropy_arb/maker/spy_runner.py`](../../../entropy_arb/maker/spy_runner.py)**：
  - `preflight_spy`（`--preflight`）：一条命令校验 `config_meta`（配置 hash/commit、禁止回放账本、`t_stale_book_sec <= 5`、`margin_l2 == 0.6`、`boost_window.verified` 状态）、`admission`（`provenance`、准入文档版本、`Arcus` `ONLINE`、`RH` `active` 非冻结非强减乘数为 1 且未复核拆股前锁 `market_id=26` / 复核后放行新 `market_id` 并始终拒现货、`CorporateWatch` 日历刷新）、`sampler_coverage`（与 `spy_depth_sampler.check_coverage` 同口径）、`clock_sync`（NTP 同步 + 两所 HTTP `Date` 偏差 ≤ 5 s）、`ledger`（SQLite `BEGIN IMMEDIATE` 可写锁与未确认锁存 `L2/L3/HALT` 检查）、`books_fresh`、`dead_man`（CLI `--preflight` 实发签名 `scheduleCancel` 武装后立即解除；守护启动模式只武装不解除）、`rate_limit`（Arcus order/cancel 池与 RH `volume_quota_remaining`）、`capital_and_margin`（两所独立不互抵、保证金 `< 60%`、RH SPY 满仓 `pos_cap_usd` 占用 ≤ 40% 即 IMF ≤ 20% / ≥ 5x 杠杆）、`telegram`（支持 `--ping-telegram` 实测发信）。
  - `run_spy_process` / `run_spy_loop` + `SdNotifier`：先跑 `preflight_spy(strict_ops=False)` 再调 `core.start(ack_risk=...)`（避免 preflight 失败提前写入 `risk_ack` 抹掉锁存），发送 `READY=1` / `WATCHDOG=1` / `STOPPING=1`；连续 3 步失败撤单护盘；每 60 s 输出 `[monitor]`（风控级别、批次、双所盘口年龄与断线、采样年龄与缺口告警、Arcus 与 RH 限频余量）；跨台北 `00:00` 及重启漏日时输出 `[daily-summary]` 汇总 `REDUCE_ONLY` 与 `L1`（不推 Telegram）。
- **[`entropy_arb/maker/core.py`](../../../entropy_arb/maker/core.py)**：仅在 SPY 模式（`self._reduce_only_mode`）下对日预算耗尽（`weekly_loss` at `REDUCE_ONLY`）、`periodic_reconcile` 与超容差 `hedge_lost` 对账调整推送 Telegram（拆股 `arcus_split`、零偏差 `hedge_lost`、L1/波动/基差不误推）；抽出共享 `latched_risk(ledger)`，**Ondo 行为完全不变**。
- **[`entropy_arb/maker/venue_arcus.py`](../../../entropy_arb/maker/venue_arcus.py) / [`venue_lighter.py`](../../../entropy_arb/maker/venue_lighter.py)**：新增只读 `ArcusRest.get_rate_limit`、`ArcusVenue.{rate_limit,equity}`（`margin_ratio` 复用 `equity()`）与 `LighterHedgeVenue.{account_limits,equity,market_imf}`（优先读取 `/api/v1/account` 仓位 `initial_margin_fraction`，回退市场 `default_initial_margin_fraction`）。
- **[`tools/spy_depth_sampler.py`](../../../tools/spy_depth_sampler.py) / [`tools/__init__.py`](../../../tools/__init__.py)**：抽出 `CoverageStats` 与 `check_coverage`（使用 `datetime.fromisoformat` 解析 UTC），修复无样本时返回码非 1 的缺口。
- **配置、服务与手册**：[`live/config-spy.yaml`](../../../live/config-spy.yaml)（不含密钥，独立 `live/logs/spy-live.db`）、[`.env.example`](../../../.env.example)、主机 `~/.config/systemd/user/spy-maker.service`（`Type=notify` + `WatchdogSec=30` + `Restart=on-failure`，演练后保持 `disabled / inactive`）、[`docs/strategies/spy-maker-ops-runbook.md`](../../../docs/strategies/spy-maker-ops-runbook.md)（上线前四步与 L2/L3/HALT 七步恢复可执行清单，按账本实际 `arcus:mainnet:...` 场所名动态检索）。

### 实机演练与口径说明

- **实机只读 preflight**（2026-11-26 21:22 CST，`.venv/bin/python -m entropy_arb.maker.spy_runner --config live/config-spy.yaml --preflight`）：
  - `PASS` 7 项：`admission`（`doc=admission-backfill-2026-11-15.md`，Arcus `SPY-USD` ONLINE、RH `SPY(26)` active）、`sampler_coverage`（3,556 min 对齐，最新 0.2 min，>5m 缺口 2 处）、`clock_sync`（NTP 同步；Arcus -0.51 s、RH -3.61 s）、`ledger` 可写、`books_fresh`（Arcus 0.4 s、RH 0.0 s）、`dead_man`（实发签名 `scheduleCancel` 武装并立即解除，零挂单）、`rate_limit`（Arcus 账户池 `20000/37984`、RH Standard `volume_quota_remaining=1000`）。
  - `WARN` 1 项：`config_meta`（`boost_window.verified=False`，禁止新开仓）。
  - `FAIL` 2 项（退出码 `1`）：`capital_and_margin`（Arcus 未入金、RH 权益 `$9.98 < $950` 且默认 IMF `50%` 2.0x > 40% 上限）与 `telegram`（`.env` 未填 `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`）。
- **systemd 演练**：无覆盖下 `ExecStartPre` / `daemon_startup` 均按预期拦截启动（exit 1/3）；临时 drop-in 模拟盘下验证 `Type=notify` `start`（`READY=1`）→ `restart`（`STOPPING=1` + 重启换 PID）→ `stop` 全闭环，清理后 `spy-maker.service` 保持 `disabled / inactive`，`spy-depth-sampler.service` 保持 `active`。
- **数字口径与绕过说明**（`CODING_STANDARDS.md`）：
  - `rate_limit` 中 `20000/40000` 与 `1000` 为交易所账户配额/余量读数，运行时发单仍由本地令牌桶 `RateLimitedVenue` 强制限速（Arcus `10/s`、RH `1.0/s`、429 暂停 `5 s`）；时钟偏差由本地 NTP 与交易所响应 `Date`（1 s 精度）估算，阈值 `±5.0 s`。
  - `tests/test_spy_runner.py` 多步/循环测试把 `rate_limit` 提至 `1000.0/s` 以免等待壁钟令牌：这仅验证流程与需求，不验证限频器本身（「这是需求，不是该部件的行为」），由不绕过限频的单点检查 `test_run_spy_process_unbypassed_rate_limiter_single_point`（真实 `10.0/s` 与 `1.0/s`、`5.0 s`）及 `test_spy_runner_unprobed_defaults_wiring`（不绕过 `PreflightProbes` 与 `CorporateWatch` 默认接线）单独覆盖。

### 变异打红证明（14/14 全部 RED 并立即还原）

1. `entropy_arb/maker/core.py:719`（`_report` 删 `weekly_loss` 例外）→ `assert (0 == 1)`
2. `entropy_arb/maker/core.py:268`（`_reconcile` 跳过 `_send`）→ `assert (0 == 1)`
3. `entropy_arb/maker/core.py:691`（`_alert_new_hedge_adjusts` 早退）→ `assert (0 == 1)`
4. `entropy_arb/maker/core.py:268`（`_reconcile` 去掉 `if self._reduce_only_mode` 保护）→ `AssertionError: assert ['[reconcile]..., venue 0.1)'] == []`
5. `entropy_arb/maker/venue_arcus.py:916`（`equity` 404 改返 `(0.0, 0.0)`）→ `assert (0.0, 0.0) is None`
6. `entropy_arb/maker/venue_lighter.py:345`（`market_imf` 跳过仓位 `initial_margin_fraction`）→ `assert 0.3 < 1e-09`
7. `tools/spy_depth_sampler.py:409`（`check_coverage` 恒置 `ok=True`）→ `AssertionError: assert (not True)`
8. `entropy_arb/maker/spy_runner.py:475`（跳过满仓 40% 杠杆门禁）→ `AssertionError: assert not True`
9. `entropy_arb/maker/spy_runner.py:355`（跳过 `latched and not ack_risk` 检查）→ `AssertionError: assert not True`
10. `entropy_arb/maker/spy_runner.py:260`（跳过 `market_type != "perp"` 拒现货）→ `AssertionError: assert 'PASS' == 'FAIL'`
11. `entropy_arb/maker/spy_runner.py:263`（忽略 `reviewed_action_ids` 放行）→ `AssertionError: assert 'FAIL' == 'PASS'`
12. `entropy_arb/maker/spy_runner.py:401`（守护模式也强行 `disarm=True`）→ `assert [False, True] == [False]`
13. `entropy_arb/maker/spy_runner.py:797`（删 `sd.notify("READY=1")`）→ `AssertionError: assert 'READY=1' in ['WATCHDOG=1', 'WATCHDOG=1', 'STOPPING=1']`
14. `entropy_arb/maker/spy_runner.py:713`（删跨日 `[daily-summary]` 日志）→ `assert False`

### 验证与双轴 Review

- **Code review**（对比 `b7326a5`）：已修复 Standards 与 Spec 两轴指出的全部实质问题（Ondo `periodic_reconcile` 保持静默不变、`run_spy_process` 先 preflight 再 `core.start` 保住锁存、守护模式不解除 dead-man、去掉 `spy-maker.service` 的 `ExecStartPre` 以使 `strict_ops=False` 重启生效、拆股复核后放行新 RH `market_id`、`[monitor]` 增补 RH 配额与采样停滞告警、重启补发漏掉的昨日日汇总、补充默认无探针路径单点检查与共享 `latched_risk` 去重）。
- **全量校验**：`TERM=xterm-256color ./scripts/check.sh`（Rich 仪表板单测需非 `dumb` 终端宽度）→ **`513 passed, 1 skipped, 19 subtests passed`**（唯一 skip 为未设 Ondo 沙盒密钥），**`mypy` 29 source files 0 issues**；`tests/test_maker_*.py` 零修改全绿。

### 人工完成余项（上线前四步）

1. Arcus index 0 与 Lighter RH 47768 各存入 ~$1,000 USDG（互不抵扣）。
2. 将 Lighter RH SPY（market 26）杠杆调整至 ≥ 5x（初始保证金率 ≤ 20%）。
3. `.env` 填入 `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` 后跑 `.venv/bin/python -m entropy_arb.maker.spy_runner --config live/config-spy.yaml --preflight --ping-telegram` 确认全绿（并完成工单 10 沙盒与最小单门）。
4. 核实 `boost_window` 真实时段填入 `live/config-spy.yaml` 后执行 `systemctl --user enable --now spy-maker.service`。
