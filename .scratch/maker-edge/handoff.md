# 交接：有没有结构性优势（maker-edge）

地图：[map.md](map.md)

## 前沿

- 2026-12-09 开图，交了优势来源假设 `assets/00-edge-hypotheses.md` 和 1 天粗筛。
- 2026-12-09：`08` 策略层 v1 与粗筛工具就绪；**2026-12-12 08:30 CST 自动跑**延迟敏感性粗筛（12-10、12-11 两个 UTC 日，20 组），结果写到 `assets/08/screen-*.jsonl`，判读规则见 08 票。io growth mode 每日检查已上线（`entropy-hl-growth.timer`）。
- 2026-12-09：`05` 代码就绪（等 VPS 部署）；`07` v1 就绪（`entropy_arb/cross/arcus_l2.py`、`l2sim.py`；对冲腿、资金费、库存在 08 补上；校准要等 12）。
- `01`、`02` done，标准已冻结（`assets/02-frozen-criteria.md`），别再改。`03` 已出暂定结果（见票），判定等 05 的 L2 和 ≥ 5 个 ET 日；口径问题已由 02b 定下（H1 只在 RTH）。`10` done（停止 H3；新线索开 `14`）。`11` done（N_trials = 5,000）。前沿：`14` 录制中（12-09 14:00 起 `entropy-tickrec-f1` → `logs/ticks-f1`；≥ 7 天后做一手数据重放，约 12-16；DSR 要等约 12-23 凑够 32 个覆盖日）；`04` 东京 AWS 已部署并开始实测；`07` 2026-12-12 已补快照覆盖可靠性与延迟分布注入（见 `assets/07/replay-upgrade-20261212.md`），校准等 12；`05` 已在 VPS 录制 ANT/NVDA/SNDK，新增离线验收工具；2026-12-12 同步 12-10/12-11 回本机跨日全量复跑，三标的 BBO 一致率 99.9998%–100%、Lighter 零断档、整日落盘 2.70 GiB，05 已 done（见 `assets/05-vps-crossday-acceptance-20261212.md`；回放重建器深度外 top 的处理留待 07）；`06` 已跑探索性首测（未关票：HY 无 ≥100ms 领先、oracle IS 下界≈0 且信号 ≤0.11bp≪价差、样本外不改善，P2a/P2b 在该样本上不支持；正式判定待多日数据于 08/09 复跑，见 `assets/06/price-discovery-20261212.md`）。
