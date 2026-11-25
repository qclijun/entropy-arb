# 01: 贯穿路径：回放数据 + 账本 + 单侧 SPY 挂单

**What to build:** 一条贯穿执行核心全部层的最细路径：用只读采样/公开成交回放模拟场所，SPY 策略只挂一侧 post-only 单，成交经账本入账，批次与库存可导出。模块边界依据[决定执行核心契约扩展与交易批次视图](../spy-maker-hedge/issues/08-decide-module-seams.md)，数量与去重依据[决定分笔对冲与异常恢复状态模型](../spy-maker-hedge/issues/06-decide-fill-hedge-recovery.md)。

- `strategy_spy.py` 最小版：`decide(snapshot)` 纯函数，只输出一侧（Arcus 买一）的期望挂单。
- 账本：先写意图再发送；`fill_id = orderId:tradeId` 去重；事件带批次标识与首笔成交时间。
- 订单链：撤单 → 等终态 → 按「批次目标量 − 链上已成交」重挂，不补单，测试断言。
- 回放输入用 `tools/spy_depth_sampler.py sample` 的 CSV 与公开成交；模拟场所由分档深度合成盘口。
- 配置沿用严格 schema；运行元数据（配置 hash、代码 commit）写入账本。
- 不新增协议基类，不复制核心。

**Blocked by:** 09（决策图：验证门槛与最终规格结构）

**Status:** done

- [x] 回放至少 1 小时样本并正常结束
- [x] 每笔发单前都有意图事件；重复与乱序成交只入账一次
- [x] 账本推导库存与模拟场所持仓逐时刻一致
- [x] 撤单重挂量 = 目标量 − 已成交量（测试断言）
- [x] `decide` 无 I/O、可单测

## 实现备注（2026-11-25）

- **新增/改动文件**：
  - `entropy_arb/maker/strategy_spy.py`：纯函数 `decide(snap, cfg)`（无 I/O），仅输出 Arcus 买一 post-only 报价，尊重 `chain_remaining` 与 `pos_cap_usd` 上限，不补单、不同侧双单。
  - `entropy_arb/maker/strategy.py`：`Snapshot` 增加可选字段 `chain_remaining: Optional[Mapping[str, float]] = None`（Ondo 默认不变）。
  - `entropy_arb/maker/lifecycle.py`：`Lifecycle(..., order_chain=False)` 新增 `_Chain`（`order_chain=True` 时启用），撤单 → 等终态 → 按「目标量 − 已成交量」重挂，并按 `GLOSSARY.md`「批次退出完成」四条件（`release_exited_chains`）释放额度；所有订单链事件附带 `batch_id` 与 `first_fill_ts`。
  - `entropy_arb/maker/sim.py`：`fill_id` 采用 `orderId:tradeId` 格式；新增 `inject_cancel_pending(polls)` 模拟撤单 `202` 非终态竞态。
  - `entropy_arb/maker/ledger.py`：`book_fill` 支持透传扩展字段；新增 `open_batch(market, venue)` 按 `(ts, fill_id)` 推导当前未平批次；修正 `events()` 类型标注以通过 `mypy`。
  - `entropy_arb/maker/core.py` / `entropy_arb/maker/risk.py`：`Core` 增加可选 `decider` 与 `order_chain`（默认保持 Ondo 行为不变），`RiskGate` 向后兼容 SPY 配置键名（台北日预算期间仍按 03 票实现）。
  - `entropy_arb/maker/config.py` / `spy-maker.example.yaml`：抽出 `_apply_capital_and_paths`，新增 `SPY_SCHEMA` 与 `load_spy_config`，按 `capital.side_usd / base_usd` 缩放美元键并校验最小名义额。
  - `tools/spy_depth_sampler.py` / `entropy_arb/maker/replay.py`：新增公开成交拉取子命令 `trades`；`replay.py` 新增 `load_spy_depth`（兼容 `spy-depth.csv` 20 列含 `>25 bps` 溢出分档）、`replay_spy`、`export_spy_state` 与 `--mode spy --export-json` CLI。
  - 测试：`tests/test_spy_decide.py`、`tests/test_spy_lifecycle.py`、`tests/test_spy_ledger.py`、`tests/test_spy_config.py`、`tests/test_spy_replay.py`。
- **2 小时+真实样本回放**：
  - 拉取成交：`tools/spy_depth_sampler.py trades --start 2026-11-25T00:00:00+00:00 --end 2026-11-25T02:09:00+00:00 --out logs/spy-trades.csv`（3,633 笔）。
  - 回放命令：`.venv/bin/python -m entropy_arb.maker.replay --mode spy --config spy-maker.example.yaml --start 2026-11-25T00:00:00+00:00 --end 2026-11-25T02:09:00+00:00 --export-json logs/spy-replay-export.json`
  - 结果：退出码 0；128 条 Arcus 深度、130 条 RH 深度、3,633 笔成交 → 1 笔报价、2 笔对冲 IOC、4 笔成交；期末 Arcus `2.792` / RH `-2.79`，`max ledger/venue mismatch 0.00e+00`，`double_sides=0`，`open_asks=0`，导出未平批次 `spy1-SPY-USD-buy-b1`（`net_qty=2.792`）。
- **验证与回归**：
  - `.venv/bin/pytest tests/test_spy_*.py tests/test_maker_*.py -q`：299 passed, 1 skipped（Ondo/Lighter/模拟器原有测试全部通过，Ondo 行为未变）。
  - `mypy --python-executable .venv/bin/python --ignore-missing-imports entropy_arb/maker tools/spy_depth_sampler.py`：Success: no issues found in 24 source files。
  - `.venv/bin/pytest -q`：377 passed, 1 skipped，仅存基线既有的 `tests/test_dashboard.py::test_renders_key_numbers`（非 TTY 80 列截断）。
