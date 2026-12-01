# 11: 1s 采集器 arcus 单市场 socket 安静时 age 虚高

**What to build:** arcus `contents.timestamp` 是该市场最后一次变动时间。08 的 socket 时钟在多市场 socket 上由其他市场推进，但 `entropy-xcollect-1s` 的 arcus socket 只订 ANT，ANT 安静超过 1s 时 age 虚高（12-01 13:00 实测 14.7% 行 > 1s），被 `max_age_ms=1000` 误判陈旧，1s 回测会少掉有效 tick。先查 arcus 是否有带交易所时间的心跳 / 其他低流量频道可推进 socket 时钟；没有则同 socket 加订 1–2 个活跃市场作时钟源（只推进时钟，不写盘）。08 把 10s 采集器 arcus 也改成一市场一 socket（12-02），33 个市场同样受影响（12-02 00:15 后全市场 >1s 约 27%）；注意「同 socket 加订活跃市场」会重新加重每 socket 负载，与 08 的分 socket 结论冲突，需先测每 socket 2 个是否仍跟得上，或找不占带宽的时钟源。实盘执行程序（03/04）的 arcus 陈旧判断同样受影响，结论要同步到那两张票。

**Blocked by:** 08

**Status:** todo

- [ ] 确认推进时钟的来源并实现；单测覆盖「本市场安静、socket 时钟仍新鲜」
- [ ] 重启后 1s 采集器 arcus age > 1s 的比例显著下降，且与 10s 采集器同秒中价对齐
- [ ] 结论写入 03 / 04 票
