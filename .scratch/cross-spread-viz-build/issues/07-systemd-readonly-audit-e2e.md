# 07: Systemd 常驻部署、只读边界审计与端到端验收

**What to build:** 参照规格 `docs/strategies/cross-spread-viz-spec.md` §1、§3、§10 与 ADR 0001，完成可常驻部署与整体验收：新增 systemd user unit `deploy/systemd/entropy-xviz.service`（`Restart=on-failure`、`Nice=10`、仅监听 `127.0.0.1:8765`，附安装与 `ssh -L 8765:127.0.0.1:8765` 远程访问说明）；增加只读与安全边界自动化审计测试，断言服务包不读取任何私钥/凭据、不包含任何写交易所路径、不包含任何 `systemctl`/控制服务调用且默认只绑环回地址；使用真实 `logs/xbooks/` 数据跑通端到端验收（冷启动 `warming_up` → 10 s SSE 实时流、左导轨全部 4 模式功能验证、单配对调参+冻结前向检验、全量重跑发起与取消、报价与健康缓存二次加载提速、全量 `scripts/check.sh` 绿灯），并把验收记录写入本票。

**Blocked by:** 03 (单配对交互调参、参数硬护栏与子进程全量重跑队列), 04 (近实时增量 Tail 通路、今日内存热区与 SSE 10s 监控), 05 (冻结参数与样本外前向检验闭环), 06 (采集健康独立视图、双覆盖率口径与历史摘要缓存)

**Status:** done

- [x] `deploy/systemd/entropy-xviz.service` 符合规格（只绑 `127.0.0.1:8765`、`Restart=on-failure`、`Nice=10`），不监听 tailscale 或公网
- [x] 自动化只读边界测试通过（静态检查 + 单测验证无私钥读取、无交易所写操作、无 systemd 服务控制）
- [x] 真实 `logs/xbooks/` 端到端冒烟覆盖全部 4 模式、SSE 心跳与推送、子进程重跑及取消、缓存命中提速，验收记录写入实现备注
- [x] `scripts/check.sh`（全量 `pytest` + 扩展后的 `mypy`）零报错通过

## 实现记录与验收（2026-11-28）

- `deploy/systemd/entropy-xviz.service`：`ExecStart=… tools/xviz.py --port 8765`、`Nice=10`、`Restart=on-failure`；头部注释含安装命令与 `ssh -L 8765:127.0.0.1:8765` 远程访问说明。绑定地址写死在 `server.HOST = "127.0.0.1"`，`tools/xviz.py` 不提供 `--host`。**未安装/启用**：本机 `127.0.0.1:8765` 目前被原型 `python -m http.server 8765 -d .scratch/cross-spread-viz/assets` 占用，需先停它再 `systemctl --user enable --now entropy-xviz`。
- SSE 心跳改为固定 30 s 一次（之前只在 30 s 无事件时才发，有 10 s `live` 事件时永远不发）。
- `tests/test_xviz_readonly.py`：AST 扫 import（禁 `maker`/`engine`/`cross.venues`/交易所 SDK/`requests`/`httpx`/`websockets`/`socket`/`dotenv` 等）+ 源码文本扫（禁 `systemctl`、`os.system`、`shell=True`、`private_key`/`secret`/`api_key`/`credential`/`.env`/`getenv`/`os.environ`、`ClientSession`）；唯一子进程是 `reruns.py` 里起 `tools/xbacktest.py`；环回绑定与 unit 指令行检查；静态页无外链；跑一遍完整流程（详情、改参、冻结、前向、健康扫描、总览、重跑）后数据目录逐文件 size/mtime 不变、新文件只落在 runs / freezes / xcache 下。
- 真实 `logs/xbooks/` 端到端（2026-11-28 13:33 UTC，端口 8766，runs/freezes 指向临时目录，数据与缓存用真实目录）：
  - 冷启动：端口 124 ms 可响应且 `/api/live` = `warming_up`，3.8 s 就绪（145 市场 / 209 对）。
  - SSE：`live` 事件每 10 s（落在 `:x1`），`: keepalive` 每 30 s；重跑期间 `rerun`/`rerun_line` 推送正常。
  - 研究台：539 对排行、单对 19,276 点三联图；近实时 209 对；`entry=25` 试算出现「当前试算 / 本 Run 参数（对照）」两行。
  - 前向检验：❄ 冻结后跳到前向页，`freeze_ts` 为服务端最新拍，entry=25 随冻结单保存。
  - 采集健康：今日 87.43%（4265/4878 拍，1 次 102 分钟断档）；历史日结果与票 08 基线一致。
  - 重跑队列：全量重跑跑到 3/197 时取消 → `cancelled`，无残留 `xbacktest` 进程。
  - 缓存：报价层 arcus.MU 11-27 解码 115.9 ms → Parquet 4.8 ms；健康 11-27 全扫 4754 ms → 缓存 3.2 ms。
  - 浏览器无任何外部请求、无 JS 异常。
- `scripts/check.sh`：614 passed, 1 skipped；mypy 44 个文件无报错。
