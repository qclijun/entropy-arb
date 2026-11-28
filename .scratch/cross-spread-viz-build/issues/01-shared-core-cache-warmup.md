# 01: 共享回测核心、报价层缓存与中枢预热

**What to build:** 参照规格 `docs/strategies/cross-spread-viz-spec.md` §3.2、§4、§5、§10，先把共享计算与数据加载层整理干净，再建 Web 界面：把报价加载与单回归配对回测入口从命令行回测工具迁入公共 `cross` 核心供 CLI 与 Web 共用；把滑动窗口中位数抽成可增量单拍推进的状态机并由 `spreads()` 直接复用；引入 `pyarrow` 实现已压缩历史日的 Parquet + snappy 报价层缓存（含参数、源 `.csv.gz` 大小/mtime 与解码/报价函数源码哈希自动失效、临时文件原子 rename、当日明文 CSV 绝不写缓存）；为共享加载器与命令行回测默认开启起始日前 `window` 秒中枢预热，并给 `tools/xbacktest.py` 补齐 `--out <path>`（写出含参数快照的 JSON）与 `stderr` 按行进度；将迁入与新增的公共核心模块纳入 `scripts/check.sh` 的 `mypy` 检查范围。

**Blocked by:** None (can start immediately)

**Status:** done

- [x] 抽取的增量滑动中位数状态机在有断档、预热期与正常区间上与原 `spreads()` 逐比特一致
- [x] 已压缩历史日命中 Parquet + snappy 缓存且文件元数据记录缓存键；参数、源 `.csv.gz` 或解码/报价源码任一变化即自动失效重建；当日明文 CSV 绝不写缓存
- [x] 并发写入通过临时文件原子 rename 安全完成
- [x] `tools/xbacktest.py` 支持 `--out <path>` 写出含参数快照的 JSON 并在 `stderr` 逐行打印进度，默认开启 `window` 秒中枢预热（实现记录说明与预热前结果差异），保持 Python 3.12 `fork` 与顶层可 pickle 约束
- [x] 迁入的公共核心模块纳入 `scripts/check.sh` 的 `mypy` 范围且全量测试与类型检查通过

## Implementation Notes

### 交付清单

- `requirements.txt`：加入 `pyarrow>=18.0`（`.venv` 实装 `pyarrow==26.0.1`）。
- [`entropy_arb/cross/sim.py`](../../../entropy_arb/cross/sim.py)：新增 `tick_spreads` 与纯计算状态机 `RollingCenter`（严格不含当前时刻、支持连续断档与递增时间戳校验），`spreads(..., start_ts=...)` 直接复用 `RollingCenter` 并支持预热截止时间过滤。
- [`entropy_arb/cross/quotes.py`](../../../entropy_arb/cross/quotes.py)：实现共用 `load_day_quotes` / `load_quotes`、`warmup_days` / `warmup_start_ts`、`atomic_write` 与 Parquet + snappy 缓存（惰性导入 `pyarrow` + `read_table(..., use_threads=False)` 保证 `fork` 安全；缓存键覆盖 `market`、`day`、`notional`、`max_age_ms`、源 `.csv.gz` 大小与 `mtime_ns` 及 `store.decode` / `sim.vwap` / `sim.quote` 源码哈希；明文 `.csv` 绝不写缓存）。
- [`entropy_arb/cross/backtest.py`](../../../entropy_arb/cross/backtest.py)：迁入共用单回归配对回测 `replay_pair` / `backtest_pair`、费率折扣解析 `load_fee_discounts` / `venue_discount` / `resolve_fees` 与顶层可 pickle 的 `SymbolJob` / `SymbolResult` / `run_symbol`。
- [`tools/xbacktest.py`](../../../tools/xbacktest.py)：切换至共享核心，新增 `--out <path>`（原子写出含参数快照的 JSON）、`--no-warmup`、`--cache-dir` 与 `stderr` 按行进度，保持 `--csv` 列兼容与 `Pool(max(1, min(args.jobs, total)))`。
- [`scripts/check.sh`](../../../scripts/check.sh)：将 `entropy_arb/cross/{sim,store,symbols,quotes,backtest}.py` 与 `tools/xbacktest.py` 纳入 `mypy` 范围（`venues.py` 因既有 `websockets` 类型报错未纳入）。
- [`tests/test_cross_core.py`](../../../tests/test_cross_core.py)：新增 14 项单测与 CLI 集成测试。

### 验证记录

- `bash scripts/check.sh`：`575 passed, 1 skipped`（`tests/test_maker_ondo.py:260` 因未配置沙盒 Ondo 凭据跳过），`mypy` `Success: no issues found in 35 source files`。
- 真实数据复测（范围：`logs/xbooks/2026-11-27` 全市场 `--jobs 4`；先清空 `logs/xcache/quotes` 测冷启动，使用墙钟计时）：
  - 冷缓存全天运行 `.venv/bin/python tools/xbacktest.py --days 2026-11-27 --jobs 4 --out /tmp/xbt-27-warm1.json`：`2.639 s`（生成 `2026-11-26` 预热缓存 `137` 个、`2026-11-27` 缓存 `207` 个 Parquet 文件）。
  - 热缓存重复运行：`0.988 s`（提速 `2.67x`），两次产出 `rows` 与 `apart` 完全一致，`fork` 进程池无死锁。
  - 当日明文 CSV 验证（`--days 2026-11-28 --symbols MU --jobs 2`）：`logs/xcache/quotes/2026-11-28` 不存在（`0` 缓存文件）。
- **默认开启 `window` 秒中枢预热 vs 预热前（`--no-warmup`）结果差异**（`2026-11-27`，`286` 对入榜、`0` 对 `apart`）：
  - `max_hours_diff = 0.000000000000`（预热只填充起始前中枢窗口，不计入 `hours` 也不在预热期开仓）。
  - 主入场档位 `15bp` 下共 `2/286` 对发生差异，汇总回合数 `1122 -> 1124`、汇总 USD `-342.53 -> -363.21`：
    - `hl-io.SKHX~hl-xyz.SKHX`：回合 `1 -> 2`，USD `-1.58 -> -12.25`（`-10.67`）
    - `hl-io.SKHX~lighter.SKHYNIXUSD`：回合 `2 -> 3`，USD `-3.13 -> -13.15`（`-10.02`）

### 变异证明（`CODING_STANDARDS.md`）

| 变异点（`文件:行`） | 注入变异 | 期望并实测打红的用例与报错 |
|---|---|---|
| `entropy_arb/cross/sim.py:113` | `insort(self._ordered, mid)` 移到 `_median` 计算之前（将当前拍混入中枢） | `test_rolling_center_matches_independent_median_across_warmup_gaps_and_duplicates`：`AssertionError: tick 1040 (idx=4) expected None, got 5.0` |
| `entropy_arb/cross/sim.py:126` | 禁用 `if start_ts is not None and t < start_ts: continue` | `test_backtest_pair_warmup_vs_no_warmup_and_replay_start_ts`：`tests/test_cross_core.py:568: assert False` |
| `entropy_arb/cross/quotes.py:94` | 缓存键 `payload["source_mtime_ns"]` 固定为 `0` | `test_quote_cache_invalidates_on_all_key_inputs`：`AssertionError: assert 3 == 4` |
| `entropy_arb/cross/quotes.py:211` | 禁用 `if plain.exists(): return _decode_day(...)` | `test_plain_csv_never_writes_cache_and_reads_live_appends`：`AssertionError: assert set() == {1795824000}` |
| `tools/xbacktest.py:134` | 固定 `warmup = False` 关闭 CLI 默认预热 | `test_xbacktest_cli_out_json_stderr_progress_and_default_warmup`：`AssertionError: assert '0' == '1'` |

全部变异随后字节级还原，复跑 `.venv/bin/python -m pytest -q tests/test_cross.py tests/test_cross_core.py`：`31 passed in 0.46s`。

### 双轴 Code Review 结论（基线 `2608c95`）

- **Standards 轴**：指出缺变异证明（已补并验证）、`atomic_write` / 预热 `start_ts` 计算 / `summary_row` 与 `json_row` 过滤排序重复（已抽出 `atomic_write`、`normalize_days`、`warmup_start_ts` 并统一 `SymbolResult.rows`）。
- **Spec 轴**：指出 `--jobs <= 0` 传给 `Pool` 会报错及 `--out` 参数快照遗漏 `--symbols`/`--venues`（已修为 `Pool(max(1, min(args.jobs, total)))` 并补全快照字段，补测 `--csv` 列兼容性）。
