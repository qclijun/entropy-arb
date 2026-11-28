# 07: Systemd 常驻部署、只读边界审计与端到端验收

**What to build:** 参照规格 `docs/strategies/cross-spread-viz-spec.md` §1、§3、§10 与 ADR 0001，完成可常驻部署与整体验收：新增 systemd user unit `deploy/systemd/entropy-xviz.service`（`Restart=on-failure`、`Nice=10`、仅监听 `127.0.0.1:8765`，附安装与 `ssh -L 8765:127.0.0.1:8765` 远程访问说明）；增加只读与安全边界自动化审计测试，断言服务包不读取任何私钥/凭据、不包含任何写交易所路径、不包含任何 `systemctl`/控制服务调用且默认只绑环回地址；使用真实 `logs/xbooks/` 数据跑通端到端验收（冷启动 `warming_up` → 10 s SSE 实时流、左导轨全部 4 模式功能验证、单配对调参+冻结前向检验、全量重跑发起与取消、报价与健康缓存二次加载提速、全量 `scripts/check.sh` 绿灯），并把验收记录写入本票。

**Blocked by:** 03 (单配对交互调参、参数硬护栏与子进程全量重跑队列), 04 (近实时增量 Tail 通路、今日内存热区与 SSE 10s 监控), 05 (冻结参数与样本外前向检验闭环), 06 (采集健康独立视图、双覆盖率口径与历史摘要缓存)

**Status:** todo

- [ ] `deploy/systemd/entropy-xviz.service` 符合规格（只绑 `127.0.0.1:8765`、`Restart=on-failure`、`Nice=10`），不监听 tailscale 或公网
- [ ] 自动化只读边界测试通过（静态检查 + 单测验证无私钥读取、无交易所写操作、无 systemd 服务控制）
- [ ] 真实 `logs/xbooks/` 端到端冒烟覆盖全部 4 模式、SSE 心跳与推送、子进程重跑及取消、缓存命中提速，验收记录写入实现备注
- [ ] `scripts/check.sh`（全量 `pytest` + 扩展后的 `mypy`）零报错通过
