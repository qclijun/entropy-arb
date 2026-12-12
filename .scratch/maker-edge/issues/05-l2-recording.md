# 在选定机房补录 arcus l2OrderbookUpdates 与 lighter 逐笔（带序号，校验断档）

Type: task
Status: done
Blocked by: 04

## Question

在 VPS 上扩展 `tools/tickrec.py`：录 arcus `l2OrderbookUpdates`（带序号，断档时重新取快照）、trades（带地址）、oraclePrices，以及 lighter 的 order_book 增量、trades 和账户 ID。录 ANT，以及 01 查明有标的的 2–3 个美股永续。验收标准：每天的序号断档率、L2 重建出的 top 与 bbo 推送逐条一致率 ≥ 99.9%、流量与磁盘占用。本机流量要经过计量节点，所以不在本机录。

## Comments

- 2026-12-09 代码就绪：`tools/tickrec.py --arcus-l2` 录 `l2OrderbookUpdates`（100 档）。序号断档写入 `arcus.l2gaps.csv`；拉取能桥接断档的 REST 快照（最多重试 3 次），以 `rest_snapshot` 帧写进 raw 文件。离线重建与 bbo 核对见 `entropy_arb/cross/arcus_l2.py`。本机 3 分钟试录：bbo 核对 2,516/2,516 一致。等 VPS 就绪后部署。lighter 的录制沿用现有 `TickFeed`。

## Answer

- 2026-12-10：VPS 部署完成，`entropy-tickrec-ant.service` 直连录制 ANT/NVDA/SNDK 的 Lighter order_book+trades 与 Arcus L2/bbo/trades/oracle；未配置交易密钥。新增 `tools/validate_tickrec.py` 做离线验收，输出 Arcus 序号断档、Lighter nonce 断档、L2 重建 top 与 bbo 一致率、文件体积；`tools/tickrec.py` 新增 `lighter.l2gaps.csv`。当前不到一天数据的三所 bbo 核对均为 100%，详细指标见 [`assets/05-vps-recording-acceptance-20261210.md`](../assets/05-vps-recording-acceptance-20261210.md)。待录满 24 小时后复跑验收再 done。
- 2026-12-12：录满 24 小时（首个完整 UTC 日 12-11）后同步 12-10、12-11 回本机，单连续 Rebuilder 跨日全量复跑：三标的 BBO 一致率 99.9998%–100%（ANT 的 6 条 ask 不一致查明为桥接快照深度 100 档之外尘埃档被替换丢失，录制无缺帧），整日断档率 ≤ 0.004%，Lighter 两日零 nonce 缺口。验收通过，见 [`assets/05-vps-crossday-acceptance-20261212.md`](../assets/05-vps-crossday-acceptance-20261212.md)。回放用重建器需补「快照覆盖区间外 top 不作有效盘口」，留待 07 票。
