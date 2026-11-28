# 01 数据规模与回测耗时实测

测于 2026-11-28 ~10:30 UTC，entropy-xcollect.service 运行中（今天的 CSV 仍在追加，collector 约 08:00 UTC 重启，今天每条序列约 880 行）。
机器：Intel Core Ultra 9 285H，16 核（每核 1 线程），30 GiB 内存；Python 3.12.14（.venv）。默认参数：interval 10 s、窗口 7200 s、$2000/腿、depth_usd 25000、max_levels 20。
数据在页缓存里是热的（前面的 inventory 刚读过一遍），所以冷盘读取会更慢；这里测的是 CPU 成本。

## 1. 单个回归配对（load_quotes 两腿 + sim.spreads + sim.simulate ×2 个 entry）

| 配对 | 范围 | 每腿行数 | quote 点 a/b | 价差点 | load_quotes | spreads | simulate(15,25) | tracemalloc 峰值 | 进程 maxrss |
|---|---|---|---|---|---|---|---|---|---|
| arcus.MU ~ lighter.MU（活跃） | 2026-11-27 | 8636 | 8225 / 8632 | 8223 | 0.155 s | 0.013 s | 0.005 s | 4.9 MiB | 38 MiB |
| hl-xyz.IBM ~ lighter.IBM（冷门） | 2026-11-27 | 2928 | 2928 / 2928 | 2928 | 0.045 s | 0.004 s | 0.002 s | 1.8 MiB | 27 MiB |
| arcus.MU ~ lighter.MU | 全部 11 天（MU 实际 6 天有文件） | 30495 | 27951 / 28037 | 26379 | 0.552 s | 0.046 s | 0.016 s | 16.5 MiB | 80 MiB |
| hl-xyz.IBM ~ lighter.IBM | 全部 11 天（实际 5 天） | 23437 | 21891 / 19841 | 19097 | 0.402 s | 0.030 s | 0.011 s | 12.2 MiB | 66 MiB |

时间来自不开 tracemalloc 的那次运行（开了以后大约慢 3–5 倍）；峰值来自另一次开 tracemalloc 的运行。maxrss 包括解释器本身约 20 MiB。
结论：一个配对的成本约 90% 花在 load_quotes 上；spreads+simulate 不到 0.07 s（全历史）。

### load_quotes 内部拆分（单腿，全部天数，单独一遍）

| 腿 | 原始解压/读字节 | store.read（读字节+切行） | decode（字符串→float 档位） | sim.quote | store.read 占比 |
|---|---|---|---|---|---|
| arcus.MU | 0.055 s | 0.121 s | 0.491 s | 0.048 s | 18%（纯 I/O+gunzip 8%） |
| lighter.MU | 0.024 s | 0.058 s | 0.246 s | 0.033 s | 17%（7%） |
| hl-xyz.IBM | 0.023 s | 0.049 s | 0.356 s | 0.036 s | 11%（5%） |
| lighter.IBM | 0.018 s | 0.038 s | 0.203 s | 0.044 s | 13%（6%） |

单日 2026-11-27 的比例相同（例如 arcus.MU：读 0.030 s / decode 0.102 s / quote 0.014 s）。瓶颈是 `store.decode`（约 73–81%），不在 gzip。

## 2. 全量 xbacktest（默认参数，--jobs 8）

| 运行 | 墙钟 | user CPU | CPU% | 单进程最大 RSS | 输出 |
|---|---|---|---|---|---|
| 全部天数 2026-11-18..28 | 24.5 s | 180.6 s | 751% | 143 MiB | 539 pairs，另有 2 对被 max-level 剔除 |
| 仅 2026-11-27（对照） | 1.7 s | 11.8 s | — | 33 MiB | 286 pairs |

全量的 CPU 时间主要花在 11-18..20 三天（533 个市场，占总行数 1150 万 / 1660 万）。

## 3. 数据规模

| UTC 日 | 文件数 | 磁盘 MB | 解压后 MB | 每序列行数 中位/最大 | 总行数 | 当日配对数 |
|---|---|---|---|---|---|---|
| 2026-11-18 | 534 | 194.2 | 1046.7 | 8178 / 8178 | 4,353,943 | 533 |
| 2026-11-19 | 533 | 214.8 | 1066.5 | 8635 / 8635 | 4,594,540 | 530 |
| 2026-11-20 | 533 | 78.8 | 398.4 | 2819 / 3940 | 1,608,445 | 530 |
| 2026-11-21 | 97 | 21.4 | 148.1 | 4260 / 4260 | 413,220 | 122 |
| 2026-11-22 | 97 | 43.2 | 301.6 | 8618 / 8618 | 835,946 | 122 |
| 2026-11-23 | 97 | 52.5 | 293.8 | 8633 / 8633 | 837,401 | 122 |
| 2026-11-24 | 97 | 52.4 | 291.8 | 8638 / 8638 | 837,886 | 122 |
| 2026-11-25 | 97 | 53.8 | 293.9 | 8639 / 8639 | 837,983 | 122 |
| 2026-11-26 | 210 | 49.2 | 283.5 | 1350 / 8635 | 891,595 | 276 |
| 2026-11-27 | 207 | 59.7 | 232.4 | 5596 / 8636 | 1,230,984 | 286 |
| 2026-11-28（今天，明文，约 2.4 h） | 145 | 27.0 | 27.0 | 880 / 880 | 127,600 | 209 |
| **合计** | — | **846.9** | **4383.8** | — | **16,569,543** | — |

- 回归配对总数（所有天 manifest 取并集，按 xbacktest 的 groups+pairs 计算）：**545**，覆盖 537 个市场、197 个 symbol；全量运行输出 539 对加 2 对剔除，其余 4 对两腿没有同时有数据的点。
- 每条序列的点数：满一天最多 8640 行（10 s 一个 tick）；全历史每条序列中位 23,440 行、最大 77,692 行；一个配对能用的价差点少于两腿各自的行数（MU 全历史 26,379 点）。
- 每天的增量：市场集合每天都在变（11-18..20 有 533 个市场，11-21..25 是 97 个，11-26 起约 207 个）。按现在约 207 个市场跑满一天估算：gz 约 60–90 MB/天（11-27 是 59.7 MB，但很多序列只录了半天，平均每行 gz 后 48.5 B × 8640 × 207 ≈ 87 MB）；当天的明文 CSV 约 350 MB（每行约 198 B）。97 个市场跑满一天约 52 MB gz。

## 异常 / 注意

- 11-20 只录了部分时间（中位 2819 行），11-21 约半天（4260 行），中间有停机。11-26 大部分序列只有 1350 行，是当天晚些时候才扩充的市场集合。
- 11-18 的 manifest 有 534 个市场，比 11-19/20 多 1 个。
- 今天的明文文件是 collector 08:00 UTC 重启后才写的，所以只有 880 行。
- 被剔除的两对：hl-io.OAI~lighter-rh.OPENAI（−678 bp）、hl-io.OAI~lighter.OPENAI（−586 bp）。

## 所用命令

```sh
nproc; lscpu | grep -E "Model name|^CPU\(s\)"
# 单配对（/tmp/xcost/pair.py，见下）；先计时，再单独测 tracemalloc 峰值
for args in "arcus.MU lighter.MU 2026-11-27" "hl-xyz.IBM lighter.IBM 2026-11-27" \
            "arcus.MU lighter.MU all" "hl-xyz.IBM lighter.IBM all"; do
  /usr/bin/time -f "wall=%es rss=%MKB" .venv/bin/python /tmp/xcost/pair.py ${=args}
  .venv/bin/python /tmp/xcost/pair.py ${=args} trace
done
# 数据规模（/tmp/xcost/inv.py：8 个进程逐文件数行、统计解压后字节，再按 manifest 用 groups/pairs 数配对）
/usr/bin/time -f "wall=%es rss=%MKB" .venv/bin/python /tmp/xcost/inv.py
# 全量回测
/usr/bin/time -v .venv/bin/python tools/xbacktest.py --jobs 8 > /tmp/xcost/full.out
/usr/bin/time -v .venv/bin/python tools/xbacktest.py --jobs 8 --days 2026-11-27 > /tmp/xcost/d27.out
```

pair.py 的做法：用 `xbacktest.load_quotes` 加载两腿 → `sim.spreads` → 用 fee_rt=10 跑 `sim.simulate`（entry 15 和 25），每一步用 perf_counter 计时；
然后对每条腿单独再跑一遍，分别计时：原始读字节（gzip.open/open，每次 read 1 MiB）、`store.read` 全部行、`store.decode` 两侧、`sim.quote`。
带 `trace` 参数时只跑主流程，并开 tracemalloc 记峰值。
