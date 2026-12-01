# 11: 1s 采集器 arcus 单市场 socket 安静时 age 虚高

**What to build:** arcus `contents.timestamp` 是该市场最后一次变动时间。08 的 socket 时钟在多市场 socket 上由其他市场推进，但 `entropy-xcollect-1s` 的 arcus socket 只订 ANT，ANT 安静超过 1s 时 age 虚高（12-01 13:00 实测 14.7% 行 > 1s），被 `max_age_ms=1000` 误判陈旧，1s 回测会少掉有效 tick。先查 arcus 是否有带交易所时间的心跳 / 其他低流量频道可推进 socket 时钟；没有则同 socket 加订 1–2 个活跃市场作时钟源（只推进时钟，不写盘）。08 把 10s 采集器 arcus 也改成一市场一 socket（12-02），33 个市场同样受影响（12-02 00:15 后全市场 >1s 约 27%）；注意「同 socket 加订活跃市场」会重新加重每 socket 负载，与 08 的分 socket 结论冲突，需先测每 socket 2 个是否仍跟得上，或找不占带宽的时钟源。实盘执行程序（03/04）的 arcus 陈旧判断同样受影响，结论要同步到那两张票。

**Blocked by:** 08

**Status:** done

- [x] 确认推进时钟的来源并实现；单测覆盖「本市场安静、socket 时钟仍新鲜」
- [x] 重启后 1s 采集器 arcus age > 1s 的比例显著下降，且与 10s 采集器同秒中价对齐
- [x] 结论写入 03 / 04 票

## 结果（2026-12-02）

证据：`assets/arcus_pong_20261202.txt`（探测输出）、`assets/arcus_channel_probe.py`、`assets/arcus_pong_probe.py`。

- 时钟源排查：公开频道 `markets` 无时间戳且约 36 KB/s；`trades` BTC 间隔可达 6.5s；`bbo` BTC 约 7 KB/s、间隔可达 1.7s（会把 08 刚卸掉的每 socket 负载加回来）；`ping` 回的 pong 不带时间。选应用层 `{"type":"ping"}`→`{"type":"pong"}`：33 市场积压 socket 上 pong 时延与帧时延同步涨到 22s（相关 1.00），即 pong 与盘口帧在同一出站队列里同序，收到 pong ⇒ 该 socket 已送达到 ping 发出时刻。不需要加订市场，与 08 的分 socket 不冲突。
- 第一版每 socket 每 0.5s ping（34 socket ≈ 68/s）触发 arcus **按 IP 共享**的消息限额：同 IP 新 socket 60s 内 0 个 pong；另一新 socket 10 个 ping 得 6 pong + 4 个 `{"type":"error","message":"Message rate limit exceeded"}`。每条 ping 恰得 pong 或该错误之一；订阅也走同一限额。确切阈值未测（在 6/s 与 68/s 之间）。
- 实现（`entropy_arb/cross/venues.py` `ArcusFeed`）：每进程一个 ping 循环（`_forever` 托管），≤ `PINGS_PER_SEC`=2，只 ping 已开、无在途 ping、socket 时钟落后 > `PING_AFTER_MS`=500 的 socket 中最落后的一个；pong 以在途 ping 的发送时间（本地钟）推进 `SocketClock`（不回退），限额错误清在途 ping 并告警；重连清在途 ping，并丢弃该 socket 的旧盘口（断线期间的更新已丢，pong 不能为旧盘口作保，等新快照）。
- 验证（两采集器 00:58:33 重启跑预算版，01:13:46 再重启跑最终版；此后均无限额错误，arcus 33/33、1/1 有盘口）：
  - 同 socket 同时刻（干净对照）：安静市场 USAR >1s 17% → 2%（预算版运行中，探测另加 2 ping/s 未被拒）；00:53 停 10s 采集器时 ANT 14% → 3%。
  - 1s 采集器 ANT：00:24–00:40（仅交易所时间）>1s 19.6%、p90 1295ms → 00:59–01:07 9.6%、p90 998ms。时段不同、样本 11 分钟，仅作参考。
  - 两采集器 ANT 同秒中价差中位 0、p99 3–6bp（n≈50，p99 即最大值）。pong 只改 age 不改价，这一项是健全性检查，不是本改动的效果。
  - 10s 采集器 arcus 全市场 >1s 25.5% → 22.6%，与重启前 22.9%（00:15–00:53）同一水平：33 个 socket 分 2 ping/s，每个约 16s 才轮到一次，**10s 采集器无明显改善**。它每 10s 采一次、做研究用，暂不加预算。
- 已知局限：
  - pong 只证明 arcus 网关→本机这段已送达；若积压在撮合→网关上游，安静市场会被误判新鲜。积压实验里 pong 与帧时延同步，但那次积压在出站侧。
  - pong 时间是本地钟、盘口时间戳是 arcus 钟，取 max 时本地钟若快于 arcus，age 偏小一个钟差。
  - 在途 ping 无超时：pong 丢失而 socket 不断，该 socket 直到重连都不再被 ping（退回仅交易所时间，安全但不告警）。
  - 限额错误不带 id，分不清被拒的是 ping 还是订阅（代码 `shortcut:` 注释）；被拒的订阅不重试，该市场到下次重连前无盘口（`two-sided fresh books` 日志可见）。重新发现市场时约 34 条订阅集中发出，余量未测。
- 变异证明（`tests/test_cross.py`，逐条改坏后还原，26 passed）：
  - M1 pong 不用在途 ping 时间；M2 删限额错误分支；M8 pong 后不清在途 ping；M9 无在途 ping 的 pong 也推进时钟；M10 限额错误不清在途 ping → `test_arcus_pong_keeps_a_quiet_socket_fresh`
  - M3 不排除在途 ping；M4 不排除未连接 socket；M5 去掉 `PING_AFTER_MS`；M11 选最新而非最落后 → `test_arcus_pings_only_the_stalest_quiet_open_socket`
  - M6 重连不清在途 ping；M7 断开后不清 `sockets[n]`；M12 重连保留旧盘口 → `test_arcus_reconnect_forgets_the_ping_owed_by_the_old_socket`
  - M13 节拍改 0.1s；M14 发送失败不清在途 ping → `test_arcus_ping_loop_paces_and_survives_a_closing_socket`
- 结论已写入 03 / 04 票（「来自 11 的结论」）。
