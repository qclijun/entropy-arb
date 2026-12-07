# 执行图交接：跨所价差回归实盘执行程序（xlive）

地图：[map.md](map.md)

## 前沿

- **2026-12-07 ANT 逐笔录制**：`entropy-tickrec-ant.service`（`tools/tickrec.py --arcus-market ANT-USD`）→ `logs/ticks-ant`：lighter order_book+trade、arcus bbo+trades+oraclePrices 原始帧与 top 变化；未录 arcus `l2OrderbookUpdates`（~230 帧/s）。首测 recv−srv p50：lighter 65ms、arcus 298ms（p95 673ms）。下一步：攒 3–5 个美股时段后评估 arcus 挂单 + lighter 对冲的被动成交 markout。
- **2026-12-07 位置/延迟**（`assets/latency-location-20261207.md`）：lighter 源站在日本、本机 ~110ms；arcus 经 Cloudflare 西雅图 ~280ms，官方称 hosted in Asia。**arcus 对吃单有 speed bump、ALO 不受、撤单优先** → 吃 arcus 陈旧报价的延迟套利被交易所结构性防御；方向候选改为 arcus 挂单 + lighter 对冲。
- **2026-12-07 用户批准跳过门槛 ①，最小仓位实盘试运行**：保证金下限改为 notional/2（`Trader.min_margin`）；`live/config-xlive-ant-live.yaml`（$40/腿、entry 20bp、**first arcus**：arcus 是落后方，3bp 上限未成交 = 已跟上、不开仓；执行器本就对称，加了 arcus 先下的整轮测试）；决策仍在整秒网格上，亚秒级需改成 lighter 推送触发；只读探测经 7898 代理 + NO_PROXY：lighter REST/ws 全通、12-07 复查两边零仓位、可用 ≥ $10（下限 = notional/2 = $20；**arcus 可用 $10–20，需入金**）；实盘 unit 未安装、未下单。
- `08` done（arcus 一市场一 socket，12-02 00:14 重启 10s 采集器）；`03` done（`tools/xlive.py --paper`，纸面与 1s 回放逐拍一致）；`04` done（`entropy_arb/cross/execute.py`：B 顺序 IOC、单腿补平即停机、closing 逐拍重试；xlive 实盘需 `mode: live` + `--confirm-live` 且两所零仓位，尚未真实下单）；`05` done（账本持久化 + 重启对账、$250 保证金、当日亏损 / 连续错误停开、单腿补平、后台成交对账；未真实下单）；`06` done（纸面 service 常驻 + Telegram 告警 + 09:00 汇总 + `--status` / `--flatten`；实盘 unit 已写未装，lighter 下单 ws 需 `mainnet.zklighter.elliot.ai` 进 NO_PROXY；资金费待实盘后统计；纸面 24h 核对 12-03 已做：无崩溃，Telegram 原经代理全失败、已改直连）；待：实盘 unit / lighter 下单代理验证 / 账户资金费，见票）；`07` done（门槛 ① 未过，见下）。门槛 ② 的纸面运行 2026-12-02 13:49 CST 起由 `entropy-xlive-paper.service` 常驻（≥3 天后用 `tools/xgate.py paper` 对照；注意门槛 ① 未过，参数未冻结）。`11` done：arcus 安静市场用受限额的应用层 ping/pong 推进 socket 时钟；arcus ws 有按 IP 共享的消息限额，实盘程序须计入（见 03 / 04 票）。
- 1s 采集器 12-02 起加录 MU、COIN、NVDA、SKHY、MRNA（arcus / lighter / lighter-rh / hl-xyz，门槛 ① 跨配对合并候选）；首个 US 时段 1s 回测均无优势，攒 3–5 个 US 时段再定去留；`tools/xgate.py replay --venues` 选配对（默认 arcus,lighter）。
- `09` done：entropy-collect 晚间无积压（p99 < 1s），SNDK 前向检验数据可用。`02`、`10`、`12` done。
- **先决问题**（已定位并修复，见 map Notes「修复第二步」）：10s 采集器 arcus 自 12-02 00:15 起与 1s 单市场 socket 同秒一致，此前的 arcus 配对结论仍存疑。

## 依赖拓扑

`{01, 02, 08} → 03 → 04 → 05 → 06`；`07` 依赖 `01, 03, 08`；`08 → 11`；`09`、`10`、`12` 独立

## 状态总览

- `01`–`12` 全部 done。实盘前提：门槛 ① 重跑通过（≥5 交易日）、门槛 ② 纸面 ≥3 天、两边可用保证金 ≥ $250（12-02 两边均不足）。前置：`entropy-xcollect-1s.service` 2026-11-30 17:10 起采 ANT 1s 数据；lighter 主网 IOC 时延已实测（见 map Notes）。
- **07 done（12-02）：门槛 ① 未通过**（35h 1s 数据，lag 1 下入场 5–20bp 净亏，25bp 净赚但只有 8 轮；lighter 3bp 先手 1s 后未成约 25%），见 `assets/gate1-report-20261202.md`。工具：`tools/xgate.py replay`（门槛 ①）、`tools/xgate.py paper`（门槛 ②）。参数不冻结；攒到 ≥ 5 个交易日再重跑。05/06 仍可做（实盘前提依旧是门槛全过）。
