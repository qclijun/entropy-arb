# 调研图表库与应用框架

Type: research
Label: wayfinder:research
Status: resolved
Assignee: qclijun (agent)
Parent: [规划跨所价差回归的可视化界面](../map.md)
Blocked by: 

## Question

在单用户 localhost、Python 后端（直接调用 `entropy_arb.cross.sim`）前提下，比较：
- 图表库：uPlot、ECharts、TradingView lightweight-charts、Plotly(.js)。看 10 万–100 万点时间序列渲染、点标记（进出场）、多图联动缩放 / 十字线、实时追加、许可证、包体积。
- 应用形态：全 Python 框架（Streamlit、NiceGUI、Panel）对比 FastAPI/类似 + 轻前端（无构建或最小构建）。看实时推送（WS/SSE）、长任务（重跑回测）支持、与 multiprocessing 共存、可维护性。

每项结论附官方来源 URL 与日期；未公开项标 UNKNOWN。

## Context

产物写到 `../assets/02-survey.md`。

## Resolution

完整对照表与来源见 `../assets/02-survey.md`（访问日期 2026-11-28）。只给比较结论，选型留给票 03。
- 前提更正：`multiprocessing.Pool` 在 `tools/xbacktest.py`，不在 `sim.py`；Python 3.14 在 Linux 上默认 `forkserver`，worker 必须可 pickle。Pool 的 worker 是 daemon，不能再开子进程。
- uPlot（MIT，22 KB gz）：最快、最小，内置 `uPlot.sync` 联动；没有标记 API（用点 series 或 hooks 画），追加靠 `setData` 整组替换。
- ECharts（Apache-2.0，368 KB gz）：`connect` 联动，`markPoint`/`dataZoom`/`lttb` 全内置；line 系列不支持 `appendData`，大数据吞吐没有官方数字（UNKNOWN）。
- LWC v5（Apache-2.0，**附 TradingView 署名义务**，62 KB gz）：`createSeriesMarkers`、`update` 逐点追加、panes 共用时间轴、可选 conflation；跨 chart 联动要手写，按逻辑索引对齐。
- Plotly.js（MIT，1.48 MB gz，gl2d 分包 504 kB）：scattergl 能画 100 万点，但每页只有 8–16 个 WebGL context；跨 div 不联动，只能在一个 figure 里用子图配 `matches`。
- Streamlit：每次交互整脚本重跑，没有推送，文档声明不支持应用内多线程，不适合长回测加实时追加。
- NiceGUI：底层是 FastAPI，WebSocket 常连；有 `run.io_bound` / `run.cpu_bound`（spawn）和 `ui.uplot` / `ui.echart`（无增量追加）。
- Panel：Bokeh WS 加 periodic callback，可跑在 FastAPI 上；长任务走 asyncify 或 Dask；没有 uPlot/LWC pane。
- FastAPI + 无构建前端：原生 WS 和 SSE（0.135+），图表库任选；长任务自己用线程或子进程接 Pool。
- UNKNOWN：ECharts/LWC 官方吞吐数字；uPlot master 与 1.6.32 的差异；executor worker 里嵌套 Pool；LWC 署名对 localhost 是否适用；NiceGUI 大数组更新的传输量。
