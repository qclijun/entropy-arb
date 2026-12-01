# 03: 纸面模式贯穿路径

**What to build:** `tools/xlive.py --paper --config live/config-xlive-ant.yaml` 端到端跑通：订阅两场所盘口（复用 maker 适配器的 `book()`，不需凭据也能跑）→ 1s 固定节拍取盘口、`sim.quote` 按 notional 深度成交价 → `RollingCenter`（启动从 `logs/xbooks-1s/` 读最近 2h 预热，覆盖不足不交易）→ 01 状态机 → 纸面成交（下一拍盘口按深度成交）→ 写账本（`maker/ledger.py`，`kind="round"` 等事件，标 `paper`）到 `logs/xlive/`。配置文件含配对、场所、参数、notional、mode。

**Blocked by:** 01, 08

**Status:** todo

- [ ] 纸面跑 1h 无异常，账本里有 tick 摘要与 round 事件
- [ ] 预热中枢与 `xbacktest --data logs/xbooks-1s` 同时刻中枢一致
- [ ] 任一盘口陈旧 > 5s 不开仓
- [ ] 提供 `entropy_arb/cross/live.py` 核心与 `tools/xlive.py` 入口；纳入 mypy

## 来自 11 的结论（2026-12-02）

- arcus 盘口新鲜度不能用本地收帧时间，也不能只用帧内 `contents.timestamp`（那是该市场最后变动时间，安静市场会虚高）。用 socket 时钟 = max(最新 `contents.timestamp`, 已回 pong 的 ping 的发送时间)：应用层 `{"type":"ping"}` 的 pong 与盘口帧同序排队（33 市场积压 socket 上两者一起涨到 22s，相关 1.00），pong 回来即证明该 socket 已送达到 ping 发出时刻。实现见 `entropy_arb/cross/venues.py` `ArcusFeed`（`on_raw` / `ping_target` / `_ping_loop`）。
- arcus ws 有**按 IP 共享**的消息限额，超额回 `{"type":"error","message":"Message rate limit exceeded"}`（每条 ping 恰得 pong 或该错误之一）；订阅消息也计入。本机两采集器各 ≤ 2 ping/s 时另一 socket 2/s 无拒绝；68/s 大量拒绝。实盘程序与采集器同机，ping / 订阅都要算进这个预算，且必须处理该错误帧（被拒的订阅 = 没有盘口）。
- 局限：pong 只证明网关→本机已送达，撮合→网关上游积压看不见；pong 用本地钟、盘口用 arcus 钟，本地钟偏快则 age 偏小；限额错误不带 id，被拒的订阅不会自动重试，实盘需自己确认订阅成功（收到 `subscribed` 快照）再交易。
