# 02: 交易批次视图与序号锚点重放

**What to build:** `entropy_arb/maker/batch_view.py`，把 06 票的批次规则做成纯函数。输入账本成交事件与订单链状态，输出当前未平批次。

- 签名：`derive_batch_view(fills, orders, *, since_seq) -> BatchView`；`BatchView` 为冻结 dataclass（方向、未平基础量、经济量、首笔成交时间、归属手续费与资金费、各侧是否在等批次退出）。
- 顺序：按场所成交时间排，同时间按 `fill_id`；不按账本写入顺序。
- 真净仓匹配，任意时刻最多一个未平批次；跨批次按数量拆分手续费；RH 成本归触发它的批次；资金费归当时唯一未平批次。
- 不持久化批次事件；重启后从成交重新推导，首笔时间自然恢复。
- 锚点重放：正常从当前未平批次起点增量重放；补拉到早于锚点的成交时整体重放并写「锚点回退」事件；每 N 轮从零重算比对，不一致按对账不一致处理。
- 结合订单链与对冲在途，给出「是否在等批次退出」（四条件见 06 票）。

**Blocked by:** 01

**Status:** done

- [x] 乱序 fill 与同时间 fill 的排序有测试
- [x] 一笔跨两批次时手续费按数量拆分
- [x] 补拉到锚点之前触发整体重放并记录事件
- [x] 重启后首笔成交时间与重放前一致
- [x] 批次退出四条件判定有测试（单腿归零、撤单受理都不算退出）

## 实现备注（2026-11-25）

- **新增/改动文件**：
  - `entropy_arb/maker/batch_view.py`：冻结 dataclass `BatchView` / `OrderState`、纯函数 `derive_batch_view(fills, orders, *, since_seq)`、`batch_views_match` 与序号锚点重放器 `BatchViewTracker`。按 `(ts, fill_id)` 排序，真净仓匹配最多一个未平批次，跨批次按数量拆手续费，RH 费用按意图 `batch_id` 归属，两所资金费归当时唯一未平批次，支持 `reconcile_adjust`；仅在下一批次严格于已平批次之后开始时推进锚点，补拉早于锚点触发全量重放并写 `anchor_rollback`，每 N 轮全量比对不一致写 `batch_view_mismatch` 并触发对账/L2。
  - `entropy_arb/maker/core.py` / `lifecycle.py` / `risk.py` / `strategy.py` / `strategy_spy.py`：`Core` 在 `order_chain=True` 时于 `start()` 恢复 `batch_view`、`step()` 刷新 `BatchViewTracker` 并按四条件（`waiting_exit`）释放链；`Snapshot` 增加可选 `batch_view`；`RiskGate` 新增 `batch_mismatch`（L2）。Ondo 默认 `order_chain=False`，行为零变化。
  - `tests/test_spy_batch_view.py`：覆盖乱序与同时间排序、跨批次拆费/RH 成本/资金费/经济乘数、`reconcile_adjust`、退出四条件（含减仓侧撤单受理 `cancel_pending` 与 `MODIFY_CANCELED`）、锚点回退、N 轮全量校验 L2、无持久化批次事件的重启恢复。
- **验证与回归**：
  - `.venv/bin/pytest tests/test_spy_*.py tests/test_maker_*.py -q`：**306 passed, 1 skipped**（Ondo / Lighter / 模拟器现有测试全部通过，Ondo 行为无变化）。
  - `mypy --python-executable .venv/bin/python --ignore-missing-imports entropy_arb/maker`：**Success: no issues found in 24 source files**。
  - `.venv/bin/pytest -q`：**384 passed, 1 skipped, 1 failed**（仅存基线既有的 `tests/test_dashboard.py::test_renders_key_numbers` 非 TTY 80 列截断）。
