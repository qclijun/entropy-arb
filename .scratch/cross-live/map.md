# 跨所价差回归实盘执行程序（xlive）

Label: wayfinder:map

## Destination

为**回归配对** ANT lighter（主网）~ arcus 写实盘执行程序 `tools/xlive.py`（核心 `entropy_arb/cross/live.py`）：1s 固定节拍、与回测共用开平仓状态机，先 `--paper` 纸面交易，过三道门槛后以单腿 $500 小仓位实盘。

## Notes

- 设计决策来自 2026-11-30 ~ 12-01 的 grilling 会话（Q1–Q23 全部按推荐采纳，Q9 选 B）；变更决策先改本节再动代码。
- 术语遵循 [`GLOSSARY.md`](../../GLOSSARY.md)「跨所价差回归」：**回归配对**、**中枢**、**偏离**。
- **实盘红线**：所有门槛（见下）通过前，只允许 `--paper`；真实下单需配置 `mode: live` 且命令行 `--confirm-live`。
- **每票纪律**：每次会话至多一张票；尽量 TDD；新模块纳入 `scripts/check.sh` 的 `mypy`；完成后跑 `scripts/check.sh`、写实现记录再提交。
- 前置数据：`entropy-xcollect-1s.service` 自 2026-11-30 17:10 起以 1s 采样 ANT arcus/lighter 到 `logs/xbooks-1s/`。
- 实测（[`assets/lighter_probe_1796085606.json`](assets/lighter_probe_1796085606.json)，2026-12-01，$20 ×10 往返）：lighter 主网 IOC 发单→交易所成交中位 366ms（288–1059），成交→`place()` 返回 75ms，发单→返回 436ms；20/20 在 5bp 上限内全成，滑点中位 0bp；费 0。arcus IOC（11-26 SPY 实测）发单→成交 ~150ms，推送 ~50ms。
- **arcus 盘口两采集器不一致（2026-12-01，阻塞门槛判断）**：同一 13.7h 窗口（11-30 19:10 → 12-01 08:53）ANT arcus~lighter，10s 采集器 lag 10s → 80 轮 +$9.67；1s 采集器 lag 10s → 39 轮 −$11.68（lag 1s −$2.39）。两采集器同秒 arcus 中价 921/5451 秒差 > 3bp（最大 80bp），lighter 一致（p99 2.5bp）；分歧时 10s 版 arcus 距 lighter 中位 8.2bp、1s 版 2.9bp → 10s 采集器的 arcus 盘口可疑。两者 age 都是本地收帧时间，arcus 帧自带交易所 `contents.timestamp`（µs）却未使用；直连 80 订阅的 socket 实测 ANT 帧 lag p50 250ms、max 1.6s，CPU 14%、代理设置相同，根因未定。**此前所有基于 10s 数据的 arcus 配对回测结论（含 ANT +$6.6/天）都可能是假象。**
- **根因（2026-12-01 定位）**：10s 采集器 arcus 33 个市场共用一条 ws（~130 帧/s、~1.1 Mbit/s、服务器不支持 permessage-deflate），晚高峰经代理路径发送积压，帧到达时内容已陈旧：按与 1s 采集器逐秒对齐，ANT 陈旧中位数 17:00–19:20 ≈ 0s，19:40 起上升，22:00–00:40 达 11–13s（p90 最高 60s），02:00 后回落；同期 `[arcus#0] ConnectionClosedError(None…)`（心跳超时）多次。旧 `age_ms` 用本地收帧时间，掩盖了积压。证据：不一致秒上 10s 版与 1s 版 k 秒前的中价残差中位 0.05bp；纯 socket 测试（无采集器逻辑）33 订阅 ANT 帧延迟 p50 379ms / p99 1.09s vs 单订阅 212 / 321ms（上午，非高峰）。
- 修复第一步（未提交）：`ArcusFeed.snapshot` 的 age 改用帧内交易所 `contents.timestamp`（µs），即“交易所确认该盘口至今”；`entropy-xcollect-1s` 已重启生效；10s 采集器（就是 user 服务 `entropy-xcollect`，PID 7006）重启被权限分类器拦截，待用户执行 `systemctl --user restart entropy-xcollect`。
- 修复第二步（12-02，工单 08）：arcus 改一市场一 socket；10s 采集器 arcus age p50 7.4s→0.63s、>1s 79%→27%，ANT 与 1s 采集器同秒一致；根因（代理还是服务端按连接限速）未定。10s 数据自 2026-12-02 00:15 CST 起 arcus 可信；此前的 arcus 配对结论仍按上条存疑。
- 网络待查：强制 `HTTPS_PROXY=127.0.0.1:7898` 那次 lighter 盘口 ws 被 HTTP 400 拒（该次也未 `init_signer`，原因未分离）；默认网络环境正常。06 票定。

## Decisions so far

### 范围与门槛
- 一进程一个回归配对，配置 `live/config-xlive-ant.yaml`（`live/` 被 gitignore）。
- 门槛（全过才实盘）：① 1s 回测 lag 1、选定入场阈值、扣资金费后为正且 ≥ 50 轮（2026-12-02 用户决定：50 轮可跨多个交易对合并计）；② `--paper` ≥ 3 天，$/天 与同期 1s 回测偏差 ±50% 内且扣资金费为正；③ 实盘 $500/腿 48h：已实现扣资金费为正、实际滑点中位不劣于回测成本、无原因不明的单腿敞口或停机 → 升 $1000。
- 参数在 1s 回测后冻结一次；之前纸面用默认 entry 15 / window 7200 / exit 0 / stop 30 / max_hold 86400 / $500。改参数则前向检验重计时。

### 信号
- 1s 固定节拍，复用 `sim.quote` / `tick_spreads` / `RollingCenter`；`simulate()` 的开平仓状态机抽成回测与实盘共用的函数，测试保证同一拍序列决策一致。
- 启动从 `logs/xbooks-1s/` 读最近 2h 预热中枢；覆盖不足或数据过旧则不交易。
- 全天交易；1s 回测报告分美股交易时段 / 非交易时段。

### 执行（选项 B）
- 开仓：lighter IOC（价格上限 = 决策时按深度算的成交价 + 3bp），未成交 = 不开仓；等 `place()` 返回实际成交量与均价后，arcus IOC 对冲同量（上限 10bp）。按 lighter 实际成交价重算预期收益，不足阈值也对冲，记 `degraded`。
- arcus 腿限流 / 拒单 / 部分成交：2s 内重试 ≤ 3 次，每次放宽 5bp；仍失败 → IOC 平掉 lighter 多出部分、停机、告警。
- 平仓同序：lighter 先、arcus 按实际量跟；lighter 部分成交进入 `closing` 状态逐拍重试，60s 未完告警。
- 腿下单顺序封装成可替换函数（日后可换成同时下单）。
- 决策用 `place()` 返回的量与均价；费用与成交明细后台对账（arcus `userFills`，lighter 轮询 `/trades`），量对不上则停机。
- 纸面成交：下一拍盘口按深度成交（≈ 回测 lag 1），记入同一账本，标 `paper`。

### 风控与运维
- 同时最多一轮；不加仓。停止开新仓：当日亏损（已实现 + 中价估值）> $10、任一盘口陈旧 > 5s、连续 3 次错误。
- 单腿敞口（两腿数量差 > 一个步长）是唯一自动平仓场景；停机保留已对冲持仓。
- 每次状态变化持久化到账本；启动时与两场所实际仓位对账，不一致拒绝启动。
- 杠杆在网页手动设；启动与每次开仓前检查两边可用保证金 ≥ $250。
- Telegram（`.env` 已配）：停机、单腿敞口与补平、degraded、陈旧 > 30s、对账不一致、启停；09:00 每日汇总（资金费先忽略：持仓时间短，2026-12-02 决定待实盘运行后再按账户实付统计）。
- 控制：`systemctl stop` = 停止开新仓、保留持仓、退出；`--flatten` 按 B 顺序平仓后退出；`--status` 打印状态、两边仓位、当日盈亏。

## Tickets

拓扑：`{01, 02, 08} → 03 → 04 → 05 → 06`；`07` 依赖 `01, 03, 08`；数据质量 `08 → 11`，`09`、`10`、`12` 独立

| 编号 | 工单 | 阻塞于 | 状态 |
| --- | --- | --- | --- |
| 01 | [共用开平仓状态机](issues/01-shared-state-machine.md) | 无 | done |
| 02 | [共享场所适配器两处缺陷](issues/02-adapter-fixes.md) | 无 | done |
| 03 | [纸面模式贯穿路径](issues/03-paper-mode.md) | 01, 08 | done |
| 04 | [B 顺序下单执行与单腿处理](issues/04-execution.md) | 02, 03 | done |
| 05 | [启动对账、风控与重启恢复](issues/05-startup-risk.md) | 04 | done |
| 06 | [运维：控制命令、告警、每日汇总、systemd](issues/06-ops.md) | 05 | done |
| 07 | [门槛工具：1s 回测分时段报告与纸面对照](issues/07-gate-tooling.md) | 01, 03, 08 | done |
| 08 | [采集器按交易所时间计盘口 age，跨腿时间对齐](issues/08-exchange-time-age.md) | 无 | done |
| 09 | [entropy-collect 晚间时延验证与新鲜度口径](issues/09-entropy-collect-evening-lag.md) | 无（等晚间探测） | done |
| 10 | [前向检验停用修复前的 xbooks 补缺](issues/10-forward-replay-xbooks-fill.md) | 无 | done |
| 11 | [1s 采集器 arcus 单市场 socket 安静时 age 虚高](issues/11-single-market-arcus-quiet.md) | 08 | done |
| 12 | [hedge-markets.json 的 lighter market id 过期](issues/12-hedge-markets-stale-ids.md) | 无 | done |

- [01](issues/01-shared-state-machine.md)：`sim.Rule` 逐拍状态机，`simulate()` 改用之，真实数据回测改前改后逐比特一致。

- [02](issues/02-adapter-fixes.md)：lighter `OrderStatus.avg_px`（place 与 REST）；arcus 断线 / degraded 清盘口、仅快照恢复；9 条变异证明。

## Not yet specified

- 冻结后的具体参数：07 的 1s 回测（12-02，35h）门槛 ① 未过，暂不冻结；等 ≥ 5 个交易日的 1s 数据用 `tools/xgate.py replay` 重跑。
- 时段过滤：07 结果显示亏损全在美股时段、入场 ≥ 15bp 时非交易时段不触发 → 过滤无用，暂不加。

## Out of scope

- 多配对 / 多进程编排、Web 界面、自动参数寻优。
- 资金费进入决策（v1 只在每日汇总计入）。
- 自动设置杠杆。
