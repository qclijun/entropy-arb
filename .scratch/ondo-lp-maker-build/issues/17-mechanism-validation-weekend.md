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

## 部署落地（2026-11-14）

用户决定：**跳过工单 16 的沙盒/Lighter 门槛，直接用小仓位实盘验证**（工单 16 保持未勾选，见其备注）。

已建（不进仓库）：
- `live/config-maker.yaml`：机制验证参数（`size_usd: 2000`、`pos_cap_usd: 6000`、`weekly_loss_usd: 40`、`total_loss_usd: 300`），实盘账本 `live/logs/maker-live.db`（相对本文件解析，与回放账本分开），`t_stale_book_sec: 5`（实盘的 5 s），`t_end_buffer_sec: 10800`（17:00 ET 收窗，采用工单 11 回放建议，待你签字；示例配置是 1800）。
- `~/.config/systemd/user/ondo-maker.service` + `ondo-maker.timer`，timer 已 `enable` 并 `start`：`OnCalendar=Fri 19:50 America/New_York`，下次触发 **2026-11-21 08:50 CST / 00:50 UTC**（对应周五 19:50 ET 开窗前一小时）。`Restart=on-failure`、`RestartSec=30`、`StartLimitIntervalSec=600/Burst=3`（失败 3 次后停手），`KillSignal=SIGTERM`、`TimeoutStopSec=30`，`EnvironmentFile=<repo>/.env`。
- 运行入口自带 `.env` 读取（等同 `main.py` 的 `load_dotenv`），手工跑不需要先 `source`。

**实测阻塞（2026-11-14 19:30 CST，只读查询）**：
- **Ondo 生产账户余额 $0**（`/v1/perps/balance`：`marginBalance=0`，无持仓）→ 不能挂单。按规格 6.3 的资金准备，机制验证阶段（上限 $6k、杠杆 ≈2x）Ondo 侧约需 $3.2k。
- **Lighter Core（主网 SNDK，market 139）API key 无效**：`.env` 里的 `LIGHTER_ACCOUNT_INDEX/API_KEY_INDEX/API_PRIVATE_KEY` 在 `lighter` profile 报 `no api key returned for index 4`；同一组 key 在 `lighter-rh` profile **可用**，equity $9.98 —— 即现有 Lighter 凭据属于 RH 链账户，不是主网；RH 的 SNDK 是 market 32、`min_base 0.01`，且 $9.98 连单笔 $10 名义额都不够。
- 结论：**两条腿都还不具备实盘条件**，需要 (a) Ondo 入金，(b) Lighter 主网（market 139）的账户与 API key 并入金（约 $3.2k）。两者到位后 `python -m entropy_arb.maker.runner --config live/config-maker.yaml` 即可（timer 已在）。
- 若想改用 Lighter RH 链对冲，需要修改规格 2/07 的场所选择并加 `hedge.profile` 配置项；当前入口固定 `lighter`（主网）。

运行入口新增的安全检查：
- `preflight()`：开窗前逐腿读 `margin_ratio()`，任一腿 `used/balance ≥ 1` 或读不到即告警退出 **exit 3**（避免只有一条腿、裸挂单）。
- 凭证不可用（Ondo key 缺失、Lighter key 无效）→ 日志一行说明 + exit 3，不再抛栈。
- 盘口未就绪不阻止启动（策略本来就没有 mid 不挂单），但 `t_stale_book_sec: 5` 保证只有新鲜盘口才报价。

## 用户接受的已知风险（2026-11-28）

上线前不补、带着跑，触发时按 7.4 停止条件处理：
- 死人开关未在真实场所验证（工单 16，需沙盒 key）；进程崩溃时 15 s 兜底未经证实。
- Ondo 实盘路径不写资金费事件（`Ledger.book_funding` 只有 `live_gate.py` 调用）：周报两所资金费为 0，周亏损限额不含资金费。
- ~~Hedger 对确定性拒单仍按结果不明处理，等满 `unknown_window_sec`（30 s）再重发。~~ 2026-11-28 已修：场所明确拒单（`VenueRejected`）按新盘口退避重发并计入 `N_err`；Ondo 挂单（Lifecycle）遇明确拒单仍按结果不明等 30 s（无敞口，未改）。
- `runner.py` 只经模拟器 / 假场所验证，真实场所首跑即本工单。
- Lighter 私有回报（成交 / 部分成交 / 超时）无真实样本（工单 13），首个周末补录。
