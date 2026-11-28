# 03: 单配对交互调参、参数硬护栏与子进程全量重跑队列

**What to build:** 参照规格 `docs/strategies/cross-spread-viz-spec.md` §3.3、§6.1、§7、§9、§10，完成单回归配对调参与全量重跑闭环：在后端对单配对试算与全量重跑统一施加参数硬护栏（校验 `lag >= 1`、`0 < notional <= depth_usd`、`entry > 0`、`stop_bps > 0`、`max_hold > 0`、`exit_bps >= 0`、`window >= 600`、`0 < max_age_ms <= 60000`，越界返回 HTTP 400）；启用 `研究台` 右栏顶部内联参数条供单回归配对纯手工改参即时重算，同屏并排对照默认参数结果（常驻不可关闭的「样本内」标注，不做历史留出切分，不做跨回归配对自动寻优或网格搜索）；实现子进程全量重跑调度器（另起子进程执行命令行 `--out` 输出到独立运行目录，全局同时最多运行 1 个任务，支持取消发送 `SIGTERM`，服务进程内不开 `Pool`，实时解析 `stderr` 行进度经 SSE 推送），连通 `研究台` 快捷重跑按钮 + 底部「重跑进度与日志」标签页及左导轨独立 `重跑队列` 视图（完整参数表单、进度条、取消按钮、历史 Run 列表与排行数据源切换）。

**Blocked by:** 02 (贯穿路径：Web 服务壳、变体 B 终端与 uPlot 三联图回测浏览)

**Status:** done

- [x] 后端单测覆盖全部参数硬护栏（重点验证 `lag=0`、`exit_bps<0`、`notional>depth_usd`、`window<600`、`max_age_ms` 越界），非法入参均返回 400
- [x] `研究台` 顶部内联参数条可手工改参即时刷新三联图，并排展示与默认参数的指标对照及常驻「样本内」标注
- [x] 全量重跑强制使用同一套全局参数、以独立子进程运行、全局单任务互斥且支持取消；结果 JSON 连同参数落盘独立运行目录
- [x] `stderr` 进度流经 SSE 实时展示于 `重跑队列` 页与 `研究台` 底部日志标签页，完成后可一键切换历史 Run 刷新排行
- [x] 全部单测与 `scripts/check.sh` 通过

## 实现记录（2026-11-28）

- 护栏：`entropy_arb/xviz/guard.py`（`parse`/`parse_entries`/`check`；非数、非有限数、整数字段给小数均拒绝）。`/api/pair` 只要带任一调参字段就校验，`POST /api/runs` 总是校验（`depth_usd` 取最新录制日 `markets.json`）；越界 400。
- 单配对试算：`/api/pair?run=&pair=&entry=&notional=&window=&exit_bps=&stop_bps=&max_hold=&lag=&max_age_ms=`，回包含 `tuned`、`params`、`baseline.kpi`（本 Run 参数对照）。前端参数条「试算 / 恢复本 Run 参数」，KPI 表试算行与对照行并排；切换配对即回到本 Run 参数（避免把单配对调参带到别的配对）。
- 重跑：`entropy_arb/xviz/reruns.py`，`asyncio.create_subprocess_exec` 起 `tools/xbacktest.py --data … --out logs/xviz/runs/<UTC 时间戳>/result.json`，`start_new_session=True`，取消对进程组发 `SIGTERM`（连 Pool worker 一起停）；全局单任务，忙时 409；`stderr` 逐行落 `stderr.log` 并按 `[done/total]` 解析进度。服务关停时取消运行中的子进程。
- SSE：`GET /api/events`，连上先推当前任务快照（`rerun`），之后逐行 `rerun_line`，30 s `: keepalive`。票 04 的实时快照沿用此通道。
- 前端：`研究台` 快捷「▶ 重跑全量」用当前 Run 的全局参数、全部天数；底部「重跑进度与日志」页签；`重跑队列` 视图含完整表单（含「最近 N 天」）、进度条、日志、取消、历史 Run 表与「设为排行数据源」。
- 验证：`scripts/check.sh` 全绿（594 passed）；headless Chrome + CDP 在真实数据上验过试算对照、`lag=0` 400 提示、恢复默认、`--last 1` 重跑进度推送至完成并切换排行。
