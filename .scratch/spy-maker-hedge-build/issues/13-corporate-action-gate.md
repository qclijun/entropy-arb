# 13: 公司行动与结算事件窗口门禁

**What to build:** 按[决定公司行动与结算事件窗口的开仓规则](../../spy-maker-hedge/issues/12-decide-corporate-action-window.md)实现事件日历、禁开窗口和跨事件处置。规则以决策票 Answer 为准，本票不改规则。

- 事件日历：只读拉 Arcus `corporateActions`；拉不到、过期或解析失败时拒绝开仓（与配置为空同路径）。
- 禁开窗口：普通除息为前一交易日 09:30 ET 至除息日 10:00 ET；改每股价值的事件从首次列出到人工复核新 market id 止。窗口内仅减仓。
- 窗口起点：未平批次复用「持有到期 taker 收尾」路径，不新增执行路径。
- 跨事件：RH `status` 非 `active`、`market-settlement` 成交或 Arcus `corporateActions.version` 变化 → L3、全撤、Arcus 减到 RH 剩余腿；账本记 RH 结算成交（mark、0 费）与 Arcus 拆股重标定（无 PnL）。

**Blocked by:** 01, 03, 05

**Status:** todo

- [ ] 窗口边界（ET 夏令时切换、周末与休市日的“前一交易日”）有单测
- [ ] 日历缺失或过期时拒绝开仓有单测
- [ ] RH 结算与 Arcus 拆股入账后账本库存与场所一致
- [ ] Ondo、Lighter、模拟器既有测试保持全绿
