# 03: 纸面模式贯穿路径

**What to build:** `tools/xlive.py --paper --config live/config-xlive-ant.yaml` 端到端跑通：订阅两场所盘口（复用 maker 适配器的 `book()`，不需凭据也能跑）→ 1s 固定节拍取盘口、`sim.quote` 按 notional 深度成交价 → `RollingCenter`（启动从 `logs/xbooks-1s/` 读最近 2h 预热，覆盖不足不交易）→ 01 状态机 → 纸面成交（下一拍盘口按深度成交）→ 写账本（`maker/ledger.py`，`kind="round"` 等事件，标 `paper`）到 `logs/xlive/`。配置文件含配对、场所、参数、notional、mode。

**Blocked by:** 01, 08

**Status:** todo

- [ ] 纸面跑 1h 无异常，账本里有 tick 摘要与 round 事件
- [ ] 预热中枢与 `xbacktest --data logs/xbooks-1s` 同时刻中枢一致
- [ ] 任一盘口陈旧 > 5s 不开仓
- [ ] 提供 `entropy_arb/cross/live.py` 核心与 `tools/xlive.py` 入口；纳入 mypy
