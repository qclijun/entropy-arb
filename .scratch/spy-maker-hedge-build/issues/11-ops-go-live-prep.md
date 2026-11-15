# 11: 运维上线准备与 preflight（人工）

**What to build:** 把机制验证运行所需的部署、告警、监控与资金准备一次做完。

- systemd 部署：maker 进程与看门狗；开机自启；日志与账本路径固定。
- Telegram 告警：L2、L3、HALT、对账不一致、预算耗尽。
- 监控：采样与进程缺口（`tools/spy_depth_sampler.py coverage` 口径）、限频余量、盘口新鲜度。
- 资金：两所各约 $1,000；保证金比例门禁 60%。
- preflight 一条命令：准入记录版本与采样时点、盘口新鲜、dead-man、限频、时钟同步、账本可写、配置 hash 与 commit。

**Blocked by:** 07

**Status:** todo

- [ ] 服务、告警、监控可用，演练一次重启流程
- [ ] preflight 一条命令输出通过/失败
- [ ] 两所资金到位且不互抵
- [ ] 人工恢复步骤写成可执行清单

## 实现备注
