# 06: 采样参数定稿与配置落盘

**What to build:** 把[采样票](../spy-maker-hedge/issues/11-task-spy-depth-sampling.md)已定的六项（仓库根 `spy-maker.params.yaml`，2026-11-25 用户确认）并入 SPY maker 配置，并让「空值禁止开仓」成为代码行为。

- 六项：`max_opening_wear_usd`、`max_batch_hold_sec`、改价最小幅度、最短重报间隔、1 分钟波动阈值、基差偏离阈值。
- 加成窗口的真实时段与计分口径核实后写入窗口配置；未核实不开仓。
- 配置记录每项来源与采样时点；示例配置与文档同步更新。
- 资金走 `capital.side_usd`（base_usd $1,000，见 07 票 2026-11-24 修订）：SPY 新增的美元键（日/活动预算、`max_opening_wear_usd`、`unattributed_loss_usd`）要加进 `CAPITAL_SCALED`，并补缩放测试。

**Blocked by:** 11（决策图：SPY 双所只读盘口与成交采样）

**Status:** todo

- [ ] 六项参数有值、有来源、有采样时点
- [ ] 任一为空时拒绝开仓（测试）
- [ ] 加成窗口时段有核实记录
- [ ] 示例配置与 `docs/` 说明同步

## 实现备注
