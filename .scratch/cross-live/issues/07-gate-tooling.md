# 07: 门槛工具：1s 回测分时段报告与纸面对照

**What to build:** ① 1s 回测报告：`tools/xbacktest.py --data logs/xbooks-1s` 在 lag 1/2/3/5 下的结果，并按美股交易时段（arcus `regularTradingHours` 04:00–20:00 America/New_York）/ 非交易时段拆分；同时统计 lighter 在信号后 0.3–1s 的盘口能否在 3bp 上限内成交（未成交率）。② 纸面对照：同期纸面账本 vs 1s 回测的轮数、$/天、逐轮对齐，扣资金费。

**Blocked by:** 01, 03, 08

**Status:** todo

- [ ] 报告写到 `.scratch/cross-live/assets/`，给出门槛 ① 是否通过与建议冻结参数
- [ ] 纸面对照脚本可重复运行，输出门槛 ② 的判定
