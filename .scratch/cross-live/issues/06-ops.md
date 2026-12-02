# 06: 运维：控制命令、告警、每日汇总、systemd

**What to build:** `--flatten`（B 顺序平仓后退出）、`--status`（状态、两边仓位、当日盈亏）；SIGTERM 停开新仓、保留持仓、退出。Telegram（`maker/alert.py` 的 `telegram_from_env`）：停机、单腿敞口与补平、degraded、陈旧 > 30s、对账不一致、启停；09:00 每日汇总含两边当日实付资金费。`deploy/systemd/entropy-xlive.service`；查清 lighter 主网盘口 ws 在 service 网络环境下是否可用（2026-12-01 强制 `HTTPS_PROXY=127.0.0.1:7898` 时 HTTP 400，原因未分离），定下 `HTTPS_PROXY` / `NO_PROXY`。

**Blocked by:** 05

**Status:** todo

- [ ] `--flatten` / `--status` 在纸面与伪造场所下可用
- [ ] 告警发送失败不影响交易循环
- [ ] service 文件头注释写安装方法；纸面模式下 service 跑 24h 无异常

## 进展（2026-12-02）

- 纸面 service 已装：`deploy/systemd/entropy-xlive-paper.service`（user unit，`--paper`，账本 `logs/xlive/ANT.sqlite`，网络设置同 `entropy-xcollect-1s`：`HTTPS_PROXY=127.0.0.1:7898`、`NO_PROXY` 含 arcus/RH）。2026-12-02 13:49 CST 起常驻；前 2 分钟每分钟 60/60 拍有效，盘口 age ≤ 0.9s，NRestarts=0。
- 首启失败原因：`xlive.resolve` 调 `venues.discover` 问了全部场所，`api.rh.lighter.xyz` 连不上即整体失败；改为 `discover(session, only=配置的场所)`（变异证明：`venues.py:131` `"hl" in only`→`True`，`test_discover_asks_only_the_venues_it_is_told_to` 失败；lighter 过滤删去同样失败）。
- 实盘 unit、lighter 下单 ws 的代理问题、`--flatten` / `--status`、Telegram、每日汇总仍待做；“纸面 24h 无异常”从上述时间起算。
