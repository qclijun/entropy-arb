# 交接：有没有结构性优势（maker-edge）

地图：[map.md](map.md)

## 前沿

- 2026-12-09 开图，交了优势来源假设 `assets/00-edge-hypotheses.md` 和 1 天粗筛。
- 2026-12-09：`08` 策略层 v1 与粗筛工具就绪；**2026-12-12 08:30 CST 自动跑**延迟敏感性粗筛（12-10、12-11 两个 UTC 日，20 组），结果写到 `assets/08/screen-*.jsonl`，判读规则见 08 票。io growth mode 每日检查已上线（`entropy-hl-growth.timer`）。
- 2026-12-09：`05` 代码就绪（等 VPS 部署）；`07` v1 就绪（`entropy_arb/cross/arcus_l2.py`、`l2sim.py`；对冲腿、资金费、库存在 08 补上；校准要等 12）。
- `01`、`02` done，标准已冻结（`assets/02-frozen-criteria.md`），别再改。`03` 已出暂定结果（见票），判定等 05 的 L2 和 ≥ 5 个 ET 日；口径问题已由 02b 定下（H1 只在 RTH）。`10` done（停止 H3；新线索开 `14`）。`11` done（N_trials = 5,000）。前沿：`14` 录制中（12-09 14:00 起 `entropy-tickrec-f1` → `logs/ticks-f1`；≥ 7 天后做一手数据重放，约 12-16；DSR 要等约 12-23 凑够 32 个覆盖日）；`04` 用户已批准预算，等用户开好东京机器（AWS ap-northeast-1 / apne1-az4）并给出 SSH 访问。
