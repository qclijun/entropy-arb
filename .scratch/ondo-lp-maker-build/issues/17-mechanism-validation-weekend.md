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

## 审查修正与变异证明（2026-11-28，提交 cd1f762 / 4ac35d8 的测试）

- **修正**：Lighter SDK（`lighter/signer_client.py:285-304`）把 HTTP 400 `BadRequestException`（invalid nonce、保证金不足等）吞成 `(None, None, err)`，签名失败也是 `(None, None, err)`；网络错误直接抛出。原判定 `rejected = err is None` 把这些真实拒单全判成结果不明。改为：`send_taker` 返回的失败（err 或 `code≠200`）一律 `rejected: True`，只有 `except Exception` 分支（可能已发出）保持结果不明。测试改为真实形态：400 返回值 / `code=21120` → `VenueRejected`，抛 `ConnectionResetError` → 普通 `VenueError`。
- **变异证明**（改坏一行 → 断言变红 → 还原；脚本见会话，逐条跑 `pytest -k`）：

| 测试 | 变异点（文件:行，改成） | 期望失败 |
| --- | --- | --- |
| `test_maker_hedge::test_touch_anchored_limit_crosses_a_spread_wider_than_the_slip`（买） | `hedge.py:175` 锚点 `touch` → `mid` | `[('buy', 1000.2, …)] == [('buy', 1001.2, …)]` |
| 同上（卖） | `hedge.py:174` 卖侧 `book.best_bid()` → `mid` | `('sell', 999.8, …) == ('sell', 998.81, …)` |
| `test_touch_anchored_limit_is_capped_at_mid_plus_max_slip` | `hedge.py:177` 去掉 `min/max(raw, cap)` | `[('buy', 1010.2, …)] == [('buy', 1002.5, …)]` |
| `test_a_venue_refusal_is_retried_on_the_next_book_not_after_the_unknown_window`（终态） | `hedge.py:189` 不捕获 `VenueRejected` | `assert (0.0 == 0.0 and not True)`（成了结果不明） |
| 同上（1 s 后重发） | `hedge.py:191` 退避改固定 5 s | `assert (1 == 2)` |
| `test_repeated_refusals_back_off_and_count_toward_n_err` | `hedge.py:191` 退避改 0 | `assert (5 == 3)` |
| `test_a_transport_error_still_waits_as_unknown` | `hedge.py:189` 改捕获 `VenueError`（全当拒单） | `assert (2 == 1)`（盲目重发） |
| `test_maker_lighter_hedge::test_real_send_taker_refusal_is_venue_rejected_but_a_transport_exception_is_not`（400 / code≠200） | `venue_lighter.py:405` `rejected: True` → `False` | `VenueError: (400) Reason: Bad Request ... invalid nonce`（未抛 `VenueRejected`）；400 与 code≠200 共用这一行，先红者即 400 |
| 同上（传输异常） | `maker/venue_lighter.py:198` 一律抛 `VenueRejected` | `assert not True` |
| `test_maker_ondo::test_a_business_refusal_is_venue_rejected_and_a_5xx_is_unknown` | `venue_ondo.py:47` `OndoError(VenueRejected)` → `(VenueError)` | `OndoError: clientOrderID_chars_invalid: bad id`（未被 `VenueRejected` 捕获） |
| `test_maker_replay::test_a_hedged_fill_does_not_arm_the_unhedged_timer_for_the_next_one` | `replay.py:163` 补 tick 条件 → `False` | `assert not [{… 'ts': 25.0, 'kind': 'risk_level' …}]` |
| `test_maker_config`（`max_slip_bps` 必填） | 未单独变异：schema 缺键由既有 `_require` 测试覆盖 | — |

## 亏损上限调整（2026-11-28，用户决定）

- `live/config-maker.yaml`：`weekly_loss_usd` 从 6 改为 35，`total_loss_usd` 从 45 改为 100。
- 依据：拆股后工作日回测（`assets/backtest-report-2026-11-28.md`）里，计入 Ondo maker 2 bps 后周亏损峰值 $22.9；原来的 $6 在开窗 2 h 46 min 就触发了 L2。按 35 / 100 复测，没有 L2，交易损益 −$14.04，奖励另计。
- 规格第 189 行阶段表和第 6.3 节风控表里的限额（$40/$300 等）还没改；首个周末跑完后按实际手续费和峰值再定。

## 规模减半（2026-12-05，用户决定）

- `live/config-maker.yaml`：`capital.side_usd` 从 500 改为 250（`base_usd` 仍为 500），加载后的值：挂单 $150/侧、持仓上限 $450、未对冲告警 $75、周亏损 $17.5、累计亏损 $50。
- 资金：每边 ≥ 450/5/0.6 + 450×6.4% ≈ $179，建议两所各入金 $200（保证金占用到 60% 的 L2 线时，还能扛住周一开盘 639 bps 的跳变）。
- 本周（第 6 周）核对：Ondo SNDK 最小价格变动已回到 0.01（约 1 bps）；Lighter 主网 key 可用（market 11649）；`ondo-maker.timer` 仍是 disabled。
- 第 6 周合格市场核对（官方规则文档 https://docs.ondoperps.xyz/usdc-rewards-program.md，2026-12-04 08:16 UTC 更新）：SNDK-USD.P 在列，共 20 个合格市场，与配置 `eligible_count: 20` 一致，单市场预算 6,250 USDC。
- 资格核对改为人工（2026-12-05，用户决定）：`runner.py` 新增 `--skip-eligibility`，跳过奖励时间表与合格名单核对（启动清场、对账、保证金检查不变）；`ondo-maker.service` 的 ExecStart 已加上该参数。每周开窗前由用户在官方规则文档核对 SNDK 是否在合格名单。
- 首个实盘周末启动（2026-12-05 00:52 CST）：两所各约 $200 入金后打开 `ondo-maker.timer`，因补跑错过的触发立即拉起 service；启动清场、对账、保证金检查通过，开窗 01:05 UTC（周五 20:05 ET）→ 周一 16:00 ET 收盘退出。
- **首个窗口 L2（2026-12-05 09:06 CST）**：开窗 35 s 内 SNDK 跌约 25 bps，买侧连续成交 3 笔（4.583 SNDK ≈ $450，到持仓上限）。对冲 IOC 限价为 Lighter 对手价 −2 bps，下单往返 1.3–2 s，hedge-2/3/4 连续 0 成交；未对冲 $299 超过 $75 并持续 10 s → L2 撤单，3 s 后 hedge-5 补齐。锁定亏损约 $0.58（对冲滑点 + Ondo 手续费）。
- 处理：`hedge.slip_bps` 2 → 8；用户 09:39 用 `--ack-risk --max-steps 1` 确认 L2 后由 systemd 重启，配置哈希 2f02785e 生效，持仓在上限，只挂卖侧（减仓侧）。
- **暂停与复盘（2026-12-05 10:00 CST）**：09:45 本机网络中断触发 L2 api_errors；用户要求暂停新挂单，`ahead_depth_min_usd` 临时改为 1e15（未提交），重启被未确认的 L2 拒绝，service 停在 failed。两所持仓 Ondo 空 1.522 / Lighter 多 1.522，已对冲，Ondo 无挂单。复盘见 `assets/live-weekend1-review-2026-12-05.md`（挑单、闪烁挂单、Ondo 错误码不符 bug、告警断网）。
- **第 3、4 条修复（2026-12-05，未提交）**：Lighter 护栏（公允价 = Lighter mid × 价差中位数，`guard_cancel_bps` 1 / `guard_place_bps` 2，样本不足 1 分钟不挂单）；挂单只在「成了最优价」或护栏触发时立即撤，超出 d_cap / 前方深度不足先驻留满 t_min_rest；fill_push 记录成交时 Ondo mid、Lighter mid、公允价；Ondo 错误码修正。规格第 5 节与参数表已同步。实盘配置仍处暂停值（`ahead_depth_min_usd` 1e15），L2 api_errors 未确认。

### 2026-12-05 对冲提速 + 亚秒录制
对冲成本度量与实施见 `assets/hedge-cost-phase1-2026-12-05.md`（含 Lighter WS 成交入账 `hedge.book_ws_fills`）。`hedge.idle_sync_sec: 10` 去掉每步的 Lighter REST 拉取（它吃光 1 次/秒令牌，对冲排队 ~1 s）；`entropy-tickrec.service` 录 Lighter SNDK 毫秒级最优价。下次开窗核对：推送 → Lighter 成交 p50 应从 ~2.6 s 降到 <1 s。
