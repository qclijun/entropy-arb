# 决定应用架构与技术栈

Type: grilling
Label: wayfinder:grilling
Status: resolved
Assignee: agent
Parent: [规划跨所价差回归的可视化界面](../map.md)
Blocked by: 01, 02

## Question

选定框架与图表库、进程模型（单进程 / 后台 worker 跑回测）、后端如何复用 `sim.py`（直接 import，不复制规则）、部署（systemd user service、端口、SSH 隧道）。结论写成 ADR。

## Answer

2026-11-28 与用户经两轮 grilling 定下，全文见 [ADR 0001](../../../docs/adr/0001-cross-spread-viz-architecture.md)。

- 形态：`aiohttp.web`（已是依赖）+ 免构建静态前端；不选 FastAPI / NiceGUI / Streamlit / Panel。
- 图表：只用 uPlot 1.6.32，`uPlot.sync` 联动，点 series 画进出场，10 s 一次 `setData`；不选 LWC（断档下逻辑索引对不齐 + 署名）、ECharts、Plotly。
- 规则复用：`load_quotes` 与单配对回测步骤从 `tools/xbacktest.py` 移入 `entropy_arb/cross/`；前端不算任何派生数。
- 进程：单配对详情服务进程内 `asyncio.to_thread` 现算；全量重跑起子进程跑 `tools/xbacktest.py --out`，结果 JSON 落 `logs/xviz/runs/<run-id>/`，stderr 行进度，单任务可取消；服务进程内不开 Pool。
- 位置：`entropy_arb/xviz/`（静态在 `static/`，uPlot 入库不走 CDN），入口 `tools/xviz.py`。
- 部署：`deploy/systemd/entropy-xviz.service`，常驻，`Restart=on-failure`、`Nice=10`，只绑 `127.0.0.1:8765`，远程 `ssh -L`。
- 新包纳入 `scripts/check.sh` mypy 范围；交易接缝只保证不排除，另立 ADR。
- 前提更正：`.venv` 为 Python 3.12.14（默认 `fork`），不是票 02 所写的 3.14。
