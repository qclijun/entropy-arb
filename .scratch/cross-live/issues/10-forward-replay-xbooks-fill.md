# 10: 前向检验停用修复前的 xbooks 补缺

**What to build:** `tools/forward_replay.py` 用 10s 采集器（`logs/xbooks`）的盘口补 entropy-collect 缺失的分钟（`xbooks_rows`，`XB_MAX_AGE_MS = 10_000`）。2026-12-01 前的 xbooks 文件 `age_ms` 为收帧时间、arcus 与 HL 在晚间积压达数十秒，补进来的分钟不可信。12-01 09:00 运行（`logs/forward/20261022-0050/runs/20261201-0900/summary.json`）：三组 SNDK 各仅 1 分钟来自 xbooks；EWY / NBIS / DRAM（lighter 与 tradexyz）、PRL、XIAOMI 共 8 组各 2283–3231 分钟（约 14–19%）。修法：只采用修复后（socket 交易所时钟，`261441f` 部署之后，12-01 13:00 CST 起）的 xbooks 分钟，且两腿 age 用 `sim.Params.max_age_ms`；重跑前向检验并比较 8 组结论变化。

**Blocked by:** None (can start immediately)

**Status:** todo

- [ ] `forward_replay` 不再用修复前的 xbooks 分钟；修复后的分钟按新 age 口径过滤；单测覆盖截止时刻
- [ ] 重跑后 8 组的分钟数、净收益与改前对照记入本票
- [ ] 冻结参数不变（只换数据源，不重新冻结）
