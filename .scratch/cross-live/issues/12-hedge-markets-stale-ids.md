# 12: hedge-markets.json 的 lighter market id 过期

**What to build:** `record/hedge-markets.json` 记录的 lighter `hedge_market_id` 已过期（2026-12-01：主网 SNDK 实为 11649，记为 139；RH SNDK 实为 4110，记为 32；其余组未查）。运行时 `venue_lighter.load_market` 按 symbol 解析，不读该字段，故目前无害，但会误导手工探测（12-01 探测因此先连错市场）。按 `/api/v1/orderBooks` 刷新全部组的 id 与 `queried_at_utc`，或删除该字段并注明运行时按 symbol 解析。

**Blocked by:** None (can start immediately)

**Status:** todo

- [ ] 全部组的 lighter / RH id 与交易所一致，或字段已删除且有说明
- [ ] `tools/collect.py` 与相关测试不受影响
