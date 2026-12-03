# 06: 运维：控制命令、告警、每日汇总、systemd

**What to build:** `--flatten`（B 顺序平仓后退出）、`--status`（状态、两边仓位、当日盈亏）；SIGTERM 停开新仓、保留持仓、退出。Telegram（`maker/alert.py` 的 `telegram_from_env`）：停机、单腿敞口与补平、degraded、陈旧 > 30s、对账不一致、启停；09:00 每日汇总含两边当日实付资金费。`deploy/systemd/entropy-xlive.service`；查清 lighter 主网盘口 ws 在 service 网络环境下是否可用（2026-12-01 强制 `HTTPS_PROXY=127.0.0.1:7898` 时 HTTP 400，原因未分离），定下 `HTTPS_PROXY` / `NO_PROXY`。

**Blocked by:** 05

**Status:** done (2026-12-02)

- [x] `--flatten` / `--status` 在纸面与伪造场所下可用（`--flatten` 只对实盘：纸面仓位不跨进程，纸面下拒绝并说明）
- [x] 告警发送失败不影响交易循环
- [x] service 文件头注释写安装方法；纸面模式下 service 跑 24h 无异常（24h 核对由 12-03 13:57 的定时任务追记到本票，异常另开票）

## 进展（2026-12-02）

- 纸面 service 已装：`deploy/systemd/entropy-xlive-paper.service`（user unit，`--paper`，账本 `logs/xlive/ANT.sqlite`，网络设置同 `entropy-xcollect-1s`：`HTTPS_PROXY=127.0.0.1:7898`、`NO_PROXY` 含 arcus/RH）。2026-12-02 13:49 CST 起常驻；前 2 分钟每分钟 60/60 拍有效，盘口 age ≤ 0.9s，NRestarts=0。
- 首启失败原因：`xlive.resolve` 调 `venues.discover` 问了全部场所，`api.rh.lighter.xyz` 连不上即整体失败；改为 `discover(session, only=配置的场所)`（变异证明：`venues.py:131` `"hl" in only`→`True`，`test_discover_asks_only_the_venues_it_is_told_to` 失败；lighter 过滤删去同样失败）。
- “纸面 24h 无异常”从 13:49 起算；14:2x 因部署告警代码重启过一次（ledger 有 stop/start）。

## 控制、告警、汇总（2026-12-02）

- `entropy_arb/cross/ops.py`：`alert_text`（halt、level=单腿补平、degraded 开仓、closing 超 60s、block、无可用盘口 > 30s、refused=启动对账/保证金拒绝、start、stop、summary）；`Alerts` 每 2s 读账本新事件发 Telegram（`maker/alert.py` `telegram_from_env`，`.env` 已配），发送失败只记 `alert_failed`，交易循环不等待、不感知；停止时先写 stop 再 drain（≤15s）。`Stale`：一腿连续 > 30s 无可用报价（陈旧、深度不足或交叉都算，文案如实写）每段只报一次。`summary` / `summary_day`：09:00 Asia/Shanghai（01:00 UTC）后第一拍写 `summary`（错过整点那一拍也会在下一拍补上），统计当期 rounds/usd/opens/degraded/blocks/halts/盘口有效率。`status_text`：`--status` 只读账本（运行状态按分钟 tick 是否仍在来判断，崩溃无 stop 时显示 "not running"）、账本仓位、当日 UTC 盈亏。
- `Trader.close_all(reason)`：`--flatten`（仅 `mode: live` + `--confirm-live`）恢复仓位后按 B 顺序平完即退出；无仓位直接走正常 stop。
- SIGTERM：只置 stop，当前拍做完即退出，仓位与 `closing` 已在账本，下次启动 `restore` 续管——即“停开新仓、保留持仓、退出”。
- 默认账本：纸面 `logs/xlive/<symbol>.sqlite`（门槛 ② 读它），实盘 `<symbol>-live.sqlite`，两者锁也分开，纸面 service 常驻不挡实盘。
- 部署验证：纸面 service 用新代码重启，stop / start 两条告警发出，无 `alert_failed`。

变异证明（`/tmp/mut04.sh`，`PYTHONDONTWRITEBYTECODE=1`，跑 `tests/test_cross_execute.py tests/test_spy_venue_arcus.py tests/test_cross_ops.py`；全部被杀）：

| # | 位置 | 变异 | 失败的测试 |
|---|---|---|---|
| R1 | ops.py:26 | 删 degraded 条件 | test_routine_events_send_nothing |
| R2 | ops.py:61 | 发送异常不捕获 | test_a_failed_send_is_booked_and_the_rest_still_go_out |
| R3 | ops.py:56 | 不推进 seq | 同上 |
| R4 | ops.py:58 | 无文案也发送 | 同上 |
| R5 | ops.py:88 | 陈旧可重复报 | test_a_stale_leg_is_reported_once… |
| R6 | ops.py:88 | `>`→`>=` | 同上 |
| R7 | ops.py:86 | 恢复不复位 | 同上 |
| R8 | ops.py:96 | 汇总不分模式 | test_the_summary_counts_one_mode_over_the_day |
| R9 | ops.py:96 | 汇总不限时段 | 同上 |
| R11 | ops.py:123 | 当日起点=0 | test_status_reads_run_state… |
| R12 | execute.py:221 | close_all 无仓也开 closing | test_flatten_closes_the_whole_position… |
| R13 | ops.py:40 | stop 只看 q1 | test_each_alert_worthy_event…[stop q1=0] |
| R14 | ops.py:75 | 汇总日不偏 1h | test_a_summary_day_runs_from_09_00_shanghai |
| R15 | ops.py:113 | 存活阈值失效 | test_status_reads_run_state… |
| R16 | ops.py:122 | 不显示 closing | 同上 |
| R17 | ops.py:117 | 不显示 tick 时距 | 同上 |
| R18 | xlive.py:271 | 实盘不加 -live | test_live_and_paper_default_to_separate_ledgers |
| R19 | ops.py:112 | 忽略 stop | test_status_reads_run_state… |

未测的 xlive 接线（需网络与真实场所，只有类型检查与冒烟）：refused 事件写入、flatten 循环退出、stale / summary 追加、stop 时 drain。

评审已处理：实盘与纸面共用账本/锁、汇总整点拍被跳过即丢一天、崩溃后 `--status` 永远 running、stop 告警掩盖 q2 裸腿、stale 文案不实、flatten 无仓位时跳过 stop。未处理：`Restart=always` 下若循环内反复崩溃，每 ~30s 一对 start/stop 告警（这本身就是该看的信号）；`run()` 变长（判断题）。

**待实盘前做（未完成，如实）**：
- 每日汇总不含实付资金费：两边 adapter 都没有账户资金费接口（`venue_*.py` 无 funding 拉取）；纸面无实付。实盘前补 lighter / arcus 账户资金费拉取并 `book_funding`。
- ~~实盘 unit / lighter 代理~~ 已做（下节）。
- `--status` 仓位来自账本而非场所（场所仓位需凭证；启动时 `reconcile` 已保证二者一致）。
- 纸面 service 24h 无异常的勾选待 2026-12-03 13:49 后核对（`--status`、`journalctl`、`alert_failed`）。

## 实盘网络与 unit（2026-12-02）

- 只读探针 `assets/probe_live_adapters.py`（只打印布尔，不打印余额/仓位/密钥；arcus 不起 ws，因其会挂 scheduleCancel）。结果 `assets/probe_live_adapters-20261202.txt`：纸面 service 的网络设置下 lighter REST 正常但下单 adapter 的盘口与账户 ws 都被 7898 代理拒（HTTP 400，即 12-01 的现象，原因在代理而非 HTTPS_PROXY 强制本身）；去掉代理或把 `mainnet.zklighter.elliot.ai` 加进 `NO_PROXY` 则盘口有数据、账户 ws ready。arcus REST 两种设置都正常。
- 定下：实盘 `NO_PROXY=mainnet.zklighter.elliot.ai,api.rh.lighter.xyz,api.arcus.xyz,localhost,127.0.0.1`，`HTTPS_PROXY` 仍指 7898（Hyperliquid 等别的公共请求）。
- `deploy/systemd/entropy-xlive.service` 已写、**未安装**（门槛未过）；`Restart=no`（Halt / 拒绝启动要人看）。
- **注意**：两边当前可用保证金都 < $250，实盘启动会被拒绝（`refused`）；两边都无仓位。

## 关闭（2026-12-02，用户决定）

- 资金费先忽略：一般持仓时间很短，每日汇总不含实付资金费；待实盘运行后再按账户实付统计（届时为 lighter / arcus 补账户资金费拉取并 `book_funding`）。
- 纸面 24h 核对不阻塞关票：12-03 13:57 定时任务核对后追记于此；若有异常另开票。

## 纸面 24h 核对（2026-12-03 15:17 补跑，原定 13:57 定时任务错过）

范围 12-02 14:30 → 12-03 15:17 CST，账本 `logs/xlive/ANT.sqlite`：
- service `active`，`NRestarts=0`；12-02 16:36 的 stop/start 是部署重启，不是崩溃。
- journal 14 行 `Traceback|ERROR`：全是断线重连的 asyncio `connection_lost` 回调日志（15:09 代理 7898 短暂拒连；22:47–22:49 与 07:33 arcus / lighter `keepalive ping timeout`），均自动重连，无未处理异常。
- stale 5 次（22:47 两腿、22:49 arcus、07:33 两腿，均 31s 后恢复）；每分钟 tick 有效率 95.4%（85100 / 89248），170 分钟低于 90%（多为 52–53/60）。
- 29 轮 −$9.47；09:00 汇总事件正常写入（27 轮 −$10.47，有效率 94.7%）。
- **异常并已修**：8 次 `alert_failed`，Telegram 一条都没发出去 —— 7898 代理拒连 api.telegram.org，直连 200。两个 unit 的 NO_PROXY 加 `api.telegram.org`，纸面 service 15:2x 重启后 start 告警发送成功（无 alert_failed）。
- 结论：24h 无崩溃、无停机；告警通道此前不可用，已修复。
