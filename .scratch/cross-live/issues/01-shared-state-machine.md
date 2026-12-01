# 01: 共用开平仓状态机

**What to build:** 把 `entropy_arb/cross/sim.py` 中 `simulate()` 的开仓 / 平仓 / 止损后重新武装逻辑抽成可逐拍推进的状态机（输入：一拍的 mid / sell / buy / center 与持仓状态；输出：动作 open±1 / close(reason) / 无），`simulate()` 改为调用它。实盘与纸面模式（03）逐拍调用同一个状态机；状态可序列化以便持久化（05）。

**Blocked by:** None (can start immediately)

**Status:** done

- [x] `simulate()` 改用状态机后，在 `logs/xbooks` 与 `logs/xbooks-1s` 真实数据上与改前逐轮一致（rounds 的 t_in / t_out / side / pnl / reason）
- [x] 状态机支持 lag：决策用 k 拍、成交用 i 拍的语义保持不变；实盘调用时 lag 由执行时延自然体现
- [x] 状态（side、t_in、mid_in、stopped）可序列化为 dict 并还原；入场价属成交数据，由调用方保存（05 持久化）
- [x] 单测覆盖 revert / stop / time / 止损后重新武装

## Implementation Notes

- `entropy_arb/cross/sim.py` 新增 `Rule`：`decide(t, mid, sell, buy, center)` 返回 ±1（开该方向）/ 平仓原因 / None，不假设成交；调用方用 `opened(side, t_in, mid_in)` / `closed(reason)` 回报实际成交，`state()` / `restore()` 序列化。`simulate()` 改为调用 `Rule`，lag 与断档判断仍在 `simulate()`。
- 验证：
  - `logs/xbooks` 2026-11-27..28 全市场 `--entry 10,15,25 --csv` 改前改后 `cmp` 完全一致；`logs/xbooks-1s` ANT 逐轮一致（hours 列因当日文件增长不同）。
  - `tests/test_cross.py` 新增 2 项（未回报成交保持空仓、早于成交的决策忽略、time 出场、状态往返、止损后回到中枢才重新武装）；`scripts/check.sh` 616 passed, 1 skipped，mypy 44 files 无错。

## Comments

- 2026-12-01 做本票时发现数据问题，见 map Notes「arcus 盘口两采集器不一致」。
