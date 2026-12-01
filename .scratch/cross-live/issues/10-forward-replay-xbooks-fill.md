# 10: 前向检验停用修复前的 xbooks 补缺

**What to build:** `tools/forward_replay.py` 用 10s 采集器（`logs/xbooks`）的盘口补 entropy-collect 缺失的分钟（`xbooks_rows`，`XB_MAX_AGE_MS = 10_000`）。2026-12-01 前的 xbooks 文件 `age_ms` 为收帧时间、arcus 与 HL 在晚间积压达数十秒，补进来的分钟不可信。12-01 09:00 运行（`logs/forward/20261022-0050/runs/20261201-0900/summary.json`）：三组 SNDK 各仅 1 分钟来自 xbooks；EWY / NBIS / DRAM（lighter 与 tradexyz）、PRL、XIAOMI 共 8 组各 2283–3231 分钟（约 14–19%）。修法：只采用修复后（socket 交易所时钟，`261441f` 部署之后，12-01 13:00 CST 起）的 xbooks 分钟，且两腿 age 用 `sim.Params.max_age_ms`；重跑前向检验并比较 8 组结论变化。

**Blocked by:** None (can start immediately)

**Status:** done

- [x] `forward_replay` 不再用修复前的 xbooks 分钟；修复后的分钟按新 age 口径过滤；单测覆盖截止时刻
- [x] 重跑后 8 组的分钟数、净收益与改前对照记入本票
- [x] 冻结参数不变（只换数据源，不重新冻结）

## 结果（2026-12-01）

- 截止时刻 `XB_TRUSTED_FROM = 1796101320`（2026-12-01T05:02Z = 13:02 CST）：`entropy-xcollect.service` 13:01:45 CST 带 261441f 的改动重启后的第一个整分钟（提交 13:37 晚于重启；261441f 改的代码文件 mtime 均 ≤ 13:01:02 且工作区干净，故重启跑的就是提交内容）。之前的 xbooks tick 一律不用；之后两腿 age ≤ `sim.Params().max_age_ms`（1000 ms）。单测 `tests/test_forward_replay_xbooks.py` 覆盖截止前一天、同日截止前、截止整分钟与两腿 1500 ms 超龄。
- 对照方法：同一份数据（分钟 CSV 截至 17:24 CST）上，旧代码（HEAD 的 forward_replay）与新代码各跑一次，`--freeze` 指向 `/tmp` 里的冻结目录副本，官方 `logs/forward/20261022-0050` 的 `history.csv` / `last_run.json` 未动，下次 09:00 定时运行即用新口径。两次运行相差 1 分钟（17:25 / 17:26），只影响 SNDK 三组的 +1 分钟。冻结参数与 freeze.json 未改。
- 报告：`assets/t10-forward-replay/{summary,report}-{old,new}.json|md`。

净收益为 `net_after_funding_usd`（改前→改后）：

| 组 | 分钟 改前→改后 | 其中 xbooks | 缺口>3min | slip1 净 USD | slip2 净 USD | entropy9 净 USD | fills slip1 |
|---|---|---|---|---|---|---|---|
| EWY-lighter | 17184→14315 | 2870→0 | 25→14 | 15.74→10.24 | 8.36→6.46 | 2.28→2.46 | 73→37 |
| NBIS-lighter | 17208→14314 | 2896→1 | 23→14 | 71.35→11.96 | 62.20→9.62 | 28.77→1.15 | 93→23 |
| SNDK-lighter-rh | 14243→14244 | 1→1 | 9→9 | 6.58→6.45 | 5.70→5.58 | -0.63→-0.69 | 7→7 |
| DRAM-tradexyz | 17549→14320 | 3231→1 | 17→13 | 2.90→3.16 | 1.87→2.13 | -0.24→-0.01 | 10→10 |
| EWY-tradexyz | 17544→14318 | 3227→0 | 17→13 | 1.57→5.36 | -0.99→2.78 | 2.52→2.62 | 25→25 |
| NBIS-tradexyz | 17522→14320 | 3204→1 | 19→13 | 14.73→11.11 | 11.46→9.25 | 6.57→4.64 | 36→21 |
| SNDK-tradexyz | 14317→14318 | 1→1 | 13→13 | 0.05→-0.01 | -0.36→-0.42 | -0.92→-0.95 | 4→4 |
| DRAM-lighter | 17188→14313 | 2877→1 | 24→14 | 29.22→4.43 | 22.20→2.43 | 8.29→0.45 | 72→18 |
| SNDK-lighter | 14312→14313 | 1→1 | 14→14 | 1.73→1.78 | -1.62→-1.57 | -2.04→-2.08 | 34→34 |
| PRL-lighter | 17022→14314 | 2709→0 | 26→14 | -9.93→-5.52 | -10.42→-6.01 | -9.45→-5.04 | 33→33 |
| XIAOMI-lighter | 16500→14218 | 2283→0 | 43→25 | 61.74→41.24 | 55.10→36.41 | 17.48→-0.50 | 73→51 |

- 结论变化：lighter 腿的 NBIS（71.35→11.96）、DRAM（29.22→4.43）、XIAOMI（61.74→41.24；entropy9 由 +17.48 转负）的利润大多来自修复前的 xbooks 分钟，成交数减半以上；EWY-lighter 减三成。tradexyz 三组变动小（EWY-tradexyz 反而升），PRL 亏损收窄。SNDK 三组不受影响（原本只有 1 分钟来自 xbooks）——go-live 候选的结论不变。
- 表含全部 11 组（票面「8 组」指受影响的 8 组，SNDK 三组作对照）。
- `xbooks_rows` 只读 hl-io / hl-xyz / lighter / lighter-rh，不读 arcus，`08` 后续的 arcus 修法不影响本截止。

### 变异证明（`tests/test_forward_replay_xbooks.py`，改坏后还原，4 passed）

| 变异点 | 期望失败 |
|---|---|
| `tools/forward_replay.py:160` 删 `ts >= XB_TRUSTED_FROM and` | `test_xbooks_rows_drop_ticks_before_the_age_fix`：`['1796014920', …] != ['1796101320']` |
| `tools/forward_replay.py:160` `0 <= age <= XB_MAX_AGE_MS` → `0 <= age`（对冲腿） | `test_xbooks_rows_keep_fresh_close_and_count_seconds`：samples `'30' != '20'` |
| `tools/forward_replay.py:161` `0 <= e[0] <= XB_MAX_AGE_MS` → `0 <= e[0]`（Entropy 腿） | 同上：samples `'30' != '20'` |
| `tools/forward_replay.py:66` `XB_MAX_AGE_MS` → `10_000` | `test_xbooks_rows_drop_ticks_before_the_age_fix`：`10000 == 1000` |
