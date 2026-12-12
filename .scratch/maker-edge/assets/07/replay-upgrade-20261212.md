# 回放器升级：快照覆盖可靠性 + 延迟分布注入（07 票进展），2026-12-12

复现：`.venv/bin/python -m pytest -q tests/test_arcus_l2.py tests/test_l2sim.py tests/test_tickrec_validation.py`；验收复跑 `.venv/bin/python tools/validate_tickrec.py --out logs/ticks-ant-vps --dates 2026-12-10,2026-12-11 --market ANT-USD`（NVDA/SNDK 同命令换 `--market`，加 `--skip-lighter` 加速）。

## 1. 快照覆盖与 top 可靠性（`entropy_arb/cross/arcus_l2.py`）

快照每侧只有 100 档（05 验收实测）。重建器现在记录快照覆盖范围（ask 最高价 / bid 最低价，tick 取快照内最小价差）；delta 触及恰好一 tick 之外的价位时覆盖逐 tick 扩展，跳跃则不扩展。`top_reliable` 在盘口有效且最优买卖价都在覆盖内时为真。`events()` 在可靠性丢失时发 `hole`、恢复时发 `book`。语义：深度之外的既有档位若从未被增量宣告，价格走到那里时真实 top 不可知，不输出错误 top。

跨日全量复验结果（12-10 部分日 + 12-11 整日，口径同 05 验收）：

| 标的 | 12-11 已核对 | 一致 | mismatch | 无法核对 |
|---|---:|---:|---:|---:|
| ANT-USD | 2,843,435 | 2,843,435（100%） | **0**（此前 6） | 197,237（此前 567，主要是深度外时段） |
| NVDA-USD | 2,877,523 | 2,877,523 | 0 | 834（不变） |
| SNDK-USD | 4,834,356 | 4,834,356 | 0 | 85,283（不变，盘外未桥接窗口） |

代价如实记录：ANT 12-11 约 6.5% 的 BBO 落在覆盖外时段，回放中该时段按 hole 处理（期间无新报价决策，trade 事件仍由模拟器处理既有挂单）。订阅快照在重连时重置覆盖；长时段无快照时价格走出覆盖是常态，正式回放（08）需把 hole 占比纳入报告。另：tick 取快照内最小价差而非交易所 tick，稀疏快照下偏大、覆盖扩展偏慢，方向保守（多报 hole）；同一 delta 内多档的扩展顺序依赖 delta 内价位顺序。

## 2. 延迟分布注入（`entropy_arb/cross/l2sim.py`）

`Sim` 新增可选 `sampler(kind) -> µs`（kind ∈ feed/entry/cancel），缺省 `None` 时行为与原固定延迟逐字节一致（既有测试全绿即证据）。生产接线：`h1.Params(sample_seed=...)` 使 `Run` 构造 lognormal 采样器（中位 = latency_us 三 kind 共用），`tools/h1screen.py --sampled-seed N` 透传。`lognormal_sampler(seed, medians, sigma_log)` 的 sigma 由 REST reused RTT 拟合，sigma = ln(p99/p50)/2.326；分位可由同步落盘的 `rtt.csv` 一条命令复算：`python3 -c` 对 `logs/ticks-ant-vps/2026-12-11/rtt.csv` 按 venue 取 `reused_ms` 的 p50/p99（2026-12-11：lighter 4.8/17.2ms → sigma 0.55；arcus 12.5/27.2ms → 0.33；代码 docstring 中的 0.62/0.33 为此前全时段扫描值）。WS feed 更紧（Arcus BBO recv−srv p50 10ms、Lighter p50 3ms，12-12 全量实测，见 05 状态检查）。种子固定时逐次调用可复现。

## 3. 回放冒烟

固定延迟与采样两路各单组在 VPS 同步数据上跑通（命令：`tools/h1screen.py logs/ticks-ant-vps/2026-12-11 --latency-ms 20 --queues averse --k 0`，采样路加 `--sampled-seed 42`；均以 `/usr/bin/time -v` 计时，为实测墙钟与峰值 RSS，不是预算要求：固定路 8m44s/684MB，采样路 8m56s/684MB）。按 08 票冒烟先例，输出丢弃、不计 N_trials、PnL 不作读数；目的仅验证覆盖可靠性与采样接线后事件流可完整回放。

## 变异证明

- `arcus_l2.py:107` 覆盖上限改取 asks 最低价 → `test_beyond_snapshot_depth_top_is_unreliable_until_price_returns` 红。
- `arcus_l2.py:118` tick 扩展容差改 `< 0` → `test_coverage_extends_one_tick_at_a_time` 红。
- `arcus_l2.py:205` 可靠性丢失的 hole 分支改 `elif False` → `test_events_emit_hole_when_coverage_lost_and_book_when_regained` 红。
- `validate_tickrec.py:151` 验收门 `top_reliable` 改回 `valid` → `test_bbo_beyond_snapshot_coverage_is_unverifiable_not_mismatch` 红。
- `l2sim.py:81` entry 采样改回固定延迟 → `test_sampler_delays_entry_beyond_fixed_default` 红。
- `l2sim.py:149` feed 采样改回固定延迟 → `test_sampler_feed_shifts_strategy_clock` 红。
- `l2sim.py:169` lognormal 采样改常数中位 → `test_lognormal_sampler_is_deterministic_per_seed` 红（集合元素 >100 断言）。
- `arcus_l2.py:108` bid 覆盖下限改取 bids 最高价 → `test_bid_side_coverage_mirror` 红（`assert rb.top_reliable`）。
- `l2sim.py:79` cancel 采样改回固定延迟 → `test_sampler_cancel_delays_cancellation` 红（`old.cancel_at_us == 5100`）。
- `h1.py:102` 采样接线条件改 `if False` → `test_params_sample_seed_wires_sampler_into_sim` 红（`sampler is not None`）。

均已还原。

## 未完成

用 12 的实盘逐笔校准未做（实盘未跑）；07 票保持 open。六项拆解已由 08 的策略层（`h1.Run.split`）提供，正式口径在 08/09 判定票。
