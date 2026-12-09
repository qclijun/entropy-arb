# 在选定机房补录 arcus l2OrderbookUpdates 与 lighter 逐笔（带序号，校验断档）

Type: task
Status: open
Blocked by: 04

## Question

在 VPS 上扩展 `tools/tickrec.py`：录 arcus `l2OrderbookUpdates`（带序号，断档时重新取快照）、trades（带地址）、oraclePrices，以及 lighter 的 order_book 增量、trades 和账户 ID。录 ANT，以及 01 查明有标的的 2–3 个美股永续。验收标准：每天的序号断档率、L2 重建出的 top 与 bbo 推送逐条一致率 ≥ 99.9%、流量与磁盘占用。本机流量要经过计量节点，所以不在本机录。

## Answer
