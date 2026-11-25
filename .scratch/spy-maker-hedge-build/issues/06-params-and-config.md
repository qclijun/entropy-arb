# 06: 采样参数定稿与配置落盘

**What to build:** 把[采样票](../spy-maker-hedge/issues/11-task-spy-depth-sampling.md)已定的六项（仓库根 `spy-maker.params.yaml`，2026-11-25 用户确认）并入 SPY maker 配置，并让「空值禁止开仓」成为代码行为。

- 六项：`max_opening_wear_usd`、`max_batch_hold_sec`、改价最小幅度、最短重报间隔、1 分钟波动阈值、基差偏离阈值。
- 加成窗口的真实时段与计分口径核实后写入窗口配置；未核实不开仓。
- 配置记录每项来源与采样时点；示例配置与文档同步更新。
- 资金走 `capital.side_usd`（base_usd $1,000，见 07 票 2026-11-24 修订）：SPY 新增的美元键（日/活动预算、`max_opening_wear_usd`、`unattributed_loss_usd`）要加进 `CAPITAL_SCALED`，并补缩放测试。

**Blocked by:** 11（决策图：SPY 双所只读盘口与成交采样）

**Status:** 代码完成；加成窗口真实时段待人工核实（见下）

- [x] 六项参数有值、有来源、有采样时点
- [x] 任一为空时拒绝开仓（测试）
- [ ] 加成窗口时段有核实记录
- [x] 示例配置与 `docs/` 说明同步

## 实现备注（2026-11-25）

- **六项参数与来源**：[spy-maker.example.yaml](../../../spy-maker.example.yaml) 的值与 `spy-maker.params.yaml` 一致（[test_spy_params.py](../../../tests/test_spy_params.py) 校验同步）；新增必填 `provenance` 段，记录总来源与每项的采样口径和时段，空白即拒载。
- **空值禁止开仓**：`strategy_spy.SAMPLED_PARAMS` 六项任一缺失、为空、非有限或 ≤ 0 时 `decide` 只保留可核验减仓量（参数化测试 24 例）；`Core._strategy_cfg` 补传 `min_reprice_bps`/`t_min_rest_sec`/`vol_1m_bps`/`basis_dev_bps`；`load_spy_config` 对空值与非正值直接 `ConfigError`。
- **加成窗口**：新增 `boost_window` 段（`verified`/`source`/`verified_at`/`sessions`，时段含时区、起止、工作日、ISO 假日），`spy_boost_window(cfg)` 构造 `BoostWindow`；`verified: true` 必须同时给来源、核实日期与至少一段时段，起止相同、非 ISO 假日、空/布尔工作日均拒载。示例配置为 `verified: false`，开仓保持关闭。
  - **未核实**：Arcus 公开文档（`docs.arcus.xyz/llms.txt`）查无加成/激励活动页，真实时段与计分口径须人工从活动页面或官方公告取得后填入并置 `verified: true`。
  - 回放 CLI：窗口已核实则用配置窗口；未核实时打印提示并沿用全天窗口（仅模拟）。SPY 实盘 runner 尚不存在，接线时必须用 `spy_boost_window(cfg)`。
- **资金缩放**：`risk.unattributed_loss_usd`（$3）加入 `SPY_CAPITAL_SCALED`，缩放测试覆盖；该告警的触发逻辑尚无消费方（规格 §6），本票只落配置。
- **文档**：规格 §9 说明、窗口行与 §10 同步。
- **Code review**（medium）：已修复窗口时段校验 4 处与回放窗口接线；`unattributed_loss_usd` 无消费方按上条记录。
- 结果：`pytest -q` 469 passed, 1 skipped；`mypy entropy_arb/maker` 0 errors；回放 2026-11-25 00:00–02:09 UTC：565 fills，账本/场所最大偏差 2.66e-15。
