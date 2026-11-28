# 测量现有数据规模与回测耗时

Type: task
Label: wayfinder:task
Status: resolved
Assignee: qclijun (agent)
Parent: [规划跨所价差回归的可视化界面](../map.md)
Blocked by: 

## Question

在本机现有 `logs/xbooks`（2026-11-18 起）上实测，供缓存与按需计算决策用：
- 单回归配对单日 / 全部天数：`load_quotes` + `sim.spreads` + `sim.simulate` 各耗时、峰值内存。
- 全量 `xbacktest`（默认参数、--jobs 8）总耗时。
- 每条序列点数（每日、全历史），盘口原始 CSV / gz 读取占比。
- 回归配对总数、每日数据增量（MB）。

## Context

AFK，只读，不改代码。结果写入 `../assets/01-cost.md`。

## Resolution

详见 `../assets/01-cost.md`（16 核 Ultra 9 285H，页缓存热）。
- 单配对单日（2026-11-27）：活跃的 arcus.MU~lighter.MU 用时 load 0.155 s + spreads 0.013 s + simulate×2 0.005 s，峰值 4.9 MiB；冷门的 hl-xyz.IBM~lighter.IBM 0.045 / 0.004 / 0.002 s，1.8 MiB。
- 单配对全历史：MU 0.55 / 0.046 / 0.016 s，峰值 16.5 MiB（每腿 3 万行，26k 价差点）；IBM 0.40 / 0.030 / 0.011 s，12.2 MiB。
- 拆开 load_quotes：store.read（gunzip+切行）占 11–18%，纯 gunzip 5–8%；`store.decode` 占 73–81%，是瓶颈。
- 全量 xbacktest --jobs 8：墙钟 24.5 s，CPU 181 s，单进程最大 RSS 143 MiB，输出 539 对 + 2 对剔除；只跑 11-27 一天是 1.7 s。
- 规模：磁盘 847 MB，解压后 4.38 GB，1660 万行，537 条序列；回归配对并集 545 对（197 个 symbol）。
- 点数：每序列每天最多 8640 行；全历史每序列中位 23k 行、最大 78k 行。
- 每天增量：按现在约 207 个市场估算 gz 约 60–90 MB/天（明文约 350 MB）；市场集合变过多次（533 → 97 → 约 207），11-20、11-21、11-26 有部分停录。
