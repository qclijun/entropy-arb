# 17: 机制验证周末上线（人工）

**What to build:** 以机制验证参数在实盘跑一个周末，跑通挂撤、对冲、周日锁敞口、周一平仓。依据规格 7.2。

- 参数：每侧 `size_usd` $2k、`pos_cap_usd` $6k、`weekly_loss_usd` $40、`total_loss_usd` $300；只做 SNDK、只挂周末、Lighter Core 对冲。
- 两所备资金（规格 6.3 资金准备）；用 systemd 部署保活（参照深度采样服务）。
- 周二出周报并复盘；任一停止条件（7.4）触发则暂停。

**Blocked by:** 09, 15, 16

**Status:** ready-for-human

- [ ] 周末完整运行，无停止条件触发
- [ ] 周日 20:00 ET 无裸露敞口；周一平仓完成或按规则结转
- [ ] 周二周报与复盘记录完成

## 实盘入口（2026-11-14，开工前置）

工单 12/13 留下的"实盘入口未接线"先补上，否则 16/17 的勾选没有可跑的东西。

- 新增 `entropy_arb/maker/runner.py`：一个 asyncio 进程 = 一个策略实例 + 一个账户。
  `python -m entropy_arb.maker.runner --config maker.example.yaml [--ack-risk] [--max-steps N]`
- 组成：真实 Ondo（被动腿）+ Lighter（对冲腿）→ 各自套一层 `RateLimitedVenue`（`rate_limit.ondo_per_sec` / `lighter_per_sec`，429 暂停，**重试上限 5 次**，避免持续 429 把 `step()` 永久卡住）→ `Core`；WS 任务用 `start_tasks(stop, wake)` 启动，盘口推送、成交推送（`subscribe_fills`）、Lighter 账户/盘口通知与每秒 tick 都会唤醒 `Core.step()`。
- **一个进程只覆盖一个周末**：开窗前（最后 30 秒之前）只等不轮询；窗口内正常挂撤；周一 16:00 ET 现金收盘后自动退出，下一个周五由定时器再起一个进程，避免工作日带着周末状态空转。
- 启动顺序沿用规格 3.2：`Core.start()` 全撤 → 补拉成交 → 严格对账；对账不过或存在未确认的 L2/L3/HALT 时退出码 2 并告警（人工看过之后用 `--ack-risk` 放行）。
- 资格核对：开窗前拉公开 `/v1/rewards/v2/schedule`（`OndoRest.schedule()`，已实测可用），`eligibility()` 判定不合格或预算 < `min_weekly_budget` 时仍会做启动清场与对账，然后 `refuse_window()` 写账本 + 告警并退出 0，整个周末不挂单；schedule 拉不到按不合格处理（安全默认）。**只在开窗前生效**：窗口内重启（systemd 拉起/主机重启）不会再因资格检查而中止，否则周日收窗确认、19:45 检查与周一平仓都会被跳过；此时只告警并继续。
- 退出：SIGINT/SIGTERM → 停循环 → 取消 WS 任务 → 对 Ondo 全撤并在账本写 `cancel_all reason=shutdown`（失败只告警；进程崩溃时仍有死人开关 15 s 兜底）→ 关账本。持仓不因退出自动平（与规格一致，带到下个周末或按周一流程处理）。
- **单步失败不致命**：`step()` 抛错（REST 超时/429/5xx）会被捕获并告警（第 1 次、之后每 10 次），下一次 tick 继续；连续 3 次失败时先撤掉 Ondo 挂单（`reason=step_errors`）再继续重试，避免降级期间挂单被吃而无人对冲。
- 告警走现有 `telegram_from_env`（未配置则只写日志）。
- systemd 用户单元写在模块 docstring：`Restart=on-failure`、`KillSignal=SIGTERM`、`TimeoutStopSec=30`，Friday 定时器拉起。**单元文件需在主机上创建**（仓库不含 systemd 文件）。
- **配置必须自带账本**：拒绝 `maker.ledger` 指向 `logs/maker-replay.db`（回放/周报也用那个文件，混用会让启动对账拿回放仓位去对实盘）。实盘配置放 `live/config-maker.yaml`（`live/` 被 .gitignore 忽略），`maker.ledger: logs/maker-live.db`。
- 测试：`tests/test_maker_runner.py` 9 个（限频包装与 weekend 注入、窗口内两边挂单且退出时全撤、不合格周末不开窗 + 告警、schedule 缺失不开窗、窗口内重启继续、启动对账失败退出 2、提前数天启动不轮询、周一收盘后只走一步、单步失败后循环继续）；`test_maker_ratelimit.py` 增加有界重试；另 `test_maker_ondo.py` 断言盘口推送唤醒 live loop 与 `schedule` 是无签名公开端点，`test_maker_lighter_hedge.py` 断言 `from_env` 校验凭据且把 WS URL 的 `?readonly=true` 去掉。
- **仍然需要你**：真实凭证、资金、在场；16 的两道门通过后，才有资格谈 17 的周末。入口只做过模拟器与假场地验证，真实场所未跑过。
