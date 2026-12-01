# 04: B 顺序下单执行与单腿处理

**What to build:** 实盘执行层，腿下单顺序封装成可替换函数。开仓：lighter IOC（上限 = 决策深度成交价 + 3bp）→ 等 `place()` 返回量与均价 → arcus IOC 同量（上限 10bp）；重算预期收益，不足阈值也对冲并记 `degraded`。arcus 失败：2s 内重试 ≤ 3 次、每次放宽 5bp，仍失败则 IOC 平 lighter 多出部分、停机。平仓同序，lighter 部分成交进入 `closing` 逐拍重试，60s 告警。用伪造场所（可编排成交 / 部分成交 / 拒单 / 限流 / 时延）做测试。

**Blocked by:** 02, 03

**Status:** todo

- [ ] 伪造场所测试：lighter 未成→不开仓；lighter 部分→arcus 跟实际量；arcus 拒 3 次→补平 + 停机；平仓部分成交→closing 重试
- [ ] 数量按两场所步长取整（lighter ANT 0.0001，最小 0.1 / $10；arcus 最小 $5）
- [ ] 账本记录每腿 coid、请求价、成交量、均价、耗时
- [ ] 实盘需 `mode: live` 且 `--confirm-live`

## 来自 11 的结论（2026-12-02）

- arcus 盘口新鲜度不能用本地收帧时间，也不能只用帧内 `contents.timestamp`（那是该市场最后变动时间，安静市场会虚高）。用 socket 时钟 = max(最新 `contents.timestamp`, 已回 pong 的 ping 的发送时间)：应用层 `{"type":"ping"}` 的 pong 与盘口帧同序排队（33 市场积压 socket 上两者一起涨到 22s，相关 1.00），pong 回来即证明该 socket 已送达到 ping 发出时刻。实现见 `entropy_arb/cross/venues.py` `ArcusFeed`（`on_raw` / `ping_target` / `_ping_loop`）。
- arcus ws 有**按 IP 共享**的消息限额，超额回 `{"type":"error","message":"Message rate limit exceeded"}`（每条 ping 恰得 pong 或该错误之一）；订阅消息也计入。本机两采集器各 ≤ 2 ping/s 时另一 socket 2/s 无拒绝；68/s 大量拒绝。实盘程序与采集器同机，ping / 订阅都要算进这个预算，且必须处理该错误帧（被拒的订阅 = 没有盘口）。
- 局限：pong 只证明网关→本机已送达，撮合→网关上游积压看不见；pong 用本地钟、盘口用 arcus 钟，本地钟偏快则 age 偏小；限额错误不带 id，被拒的订阅不会自动重试，实盘需自己确认订阅成功（收到 `subscribed` 快照）再交易。
