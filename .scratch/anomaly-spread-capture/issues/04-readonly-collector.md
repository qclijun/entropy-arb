# 只读采集器上线并采满 7 天

Type: task
Status: claimed
Blocked by: 01, 02

## Question

按 02 定的市场范围，把六个场所的前 5 档盘口、资金费（以及 01 确认可用的充提状态）以交易所时间戳落盘，常驻运行 ≥ 7 天；完成时记录覆盖率、断档、本机资源占用与数据位置，作为 05 的输入。

## Comments

- 2026-12-08 实现与上线（采集进行中，**采满 7 天 = 2026-12-15 10:00 CST** 后结案）：
  - 代码：`entropy_arb/cross/cex.py`（五所目录发现 + top-5 盘口 feed；快照类帧先按市场存原文、采样时再解析；Bybit 用 `orderbook.200` 增量自建盘口）；`Market.ct`（每单位数量折成报价单位，OKX `ctVal×ctMult`、Gate `quanto_multiplier`、MEXC `contractSize`）；`symbols.split_unit / symbol`（`1000PEPE`、`SHIB1000`、HL `kPEPE` 都归到同一 token，**`groups()` 的键随之由 `1000PEPE` 变为 `PEPE`**）；`xcollect --venues`（不点名就不发现 CEX，老采集器宇宙不变）、`--record-venues`（全宇宙配对、只录部分场所）；HL 只开 fast 5 档 socket（`--max-levels 5` 时）。`tools/gate_currencies.py`：Gate 充提标志每 10 分钟一行。测试 `tests/test_cex.py` + `test_cross` 新增一条。
  - 服务（2026-12-08 09:59 CST 起）：`entropy-xcollect-cex-a`（binance/bybit/okx → `logs/xbooks-cex-a`）、`entropy-xcollect-cex-b`（gate/mexc/lighter/hl → `logs/xbooks-cex-b`）、`entropy-gate-currencies`（→ `logs/gate-currencies`）。单元文件在 `deploy/systemd/`。直连，不走 7898；Bybit REST 走 7899。
  - 宇宙：923 个 token、4100 个挂牌、8138 个配对（binance 753、bybit 807、okx 537、gate 839、mexc 611、lighter 206、hl 全部 dex 347）。
  - 实测（试跑，去掉预热）：盘口时效 p50 binance 62ms、okx 95、gate 69、bybit 163、mexc 297、lighter 70、hl 600；p99 ≤ 2.2s；> 5s 为 0；空盘口 ≤ 1%（lighter）。单进程录全部时 CPU 打满一核（~9200 帧/s，Bybit 50 档占 ~4000），拆两进程 + Bybit 200 档后各 55–62%。带宽 ~31 Mbit/s。磁盘：当天明文 ~46 GB，压缩后 ~4.6 GB/天。
  - 不采资金费：05 用各所公开历史接口补。
  - 交给 05 的口径：价格按 `split_unit` 的单位换算、数量乘 `ct`；同 token 各所价格偏离中位数 > 5% 的挂牌剔除（02）；两个根目录按 `ts` 等值拼接。

## Answer
- **2026-12-08 ~10:25 CST 暂停**：所谓「直连」并不直连——Clash Verge 开着 TUN（Mihomo 网卡，fake-ip），进程不设代理也会被接管：`exchange` 规则集（binance.com、okx.com、gateio.ws、elliot.ai、hyperliquid.xyz…）→ JA，bybit / mexc 落到 PROXY 或 MATCH，都是 JMS 计量节点（连接对端均为 198.18.x.x）。实测两采集器线上收包 19.2 Mbit/s ≈ 208 GB/天 ≈ 6 TB/月（之前说的 46 GB/天是磁盘明文，不是流量）。真直连（7898 DIRECT）到 binance/bybit/okx/mexc 被断，不可用。`entropy-xcollect-cex-a/-b` 已 stop + disable；`entropy-gate-currencies` 照跑（每 10 分钟一次 REST，量可忽略）。已采 ~25 分钟（`logs/xbooks-cex-a` 1.4 GB、`-b` 1.3 GB 明文）。待用户定流量预算后再起。

