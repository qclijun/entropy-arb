# 06: 运维：控制命令、告警、每日汇总、systemd

**What to build:** `--flatten`（B 顺序平仓后退出）、`--status`（状态、两边仓位、当日盈亏）；SIGTERM 停开新仓、保留持仓、退出。Telegram（`maker/alert.py` 的 `telegram_from_env`）：停机、单腿敞口与补平、degraded、陈旧 > 30s、对账不一致、启停；09:00 每日汇总含两边当日实付资金费。`deploy/systemd/entropy-xlive.service`；查清 lighter 主网盘口 ws 在 service 网络环境下是否可用（2026-12-01 强制 `HTTPS_PROXY=127.0.0.1:7898` 时 HTTP 400，原因未分离），定下 `HTTPS_PROXY` / `NO_PROXY`。

**Blocked by:** 05

**Status:** todo

- [ ] `--flatten` / `--status` 在纸面与伪造场所下可用
- [ ] 告警发送失败不影响交易循环
- [ ] service 文件头注释写安装方法；纸面模式下 service 跑 24h 无异常
