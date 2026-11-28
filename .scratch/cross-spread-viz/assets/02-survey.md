# 02 调研：图表库与应用框架

票：`../issues/02-survey-chart-libs-and-frameworks.md`。全部来源访问日期 **2026-11-28**。只做比较，选型留给票 03。

前提：单用户 localhost；10 s tick，约 8640 点/天/序列，全历史约 10 万到 100 万点；需要进出场标记、多图联动缩放和十字线、实时追加、长回测重跑不卡 UI。

## 0. 前提更正（读仓库代码核实）

- `multiprocessing.Pool` **不在** `entropy_arb/cross/sim.py` 里。它在 `tools/xbacktest.py:28,121`：`Pool(...).imap_unordered(run_symbol, jobs)`，`run_symbol` 是模块顶层函数（`:49`），入口有 `if __name__ == "__main__"`（`:155`）。`entropy_arb/cross/` 下没有任何 multiprocessing 调用。
- 本机是 Python 3.14.4。3.14 起，macOS 以外的 Unix 默认启动方式从 `fork` 改为 `forkserver`，所以 worker 函数和参数必须可 pickle、可从模块导入。来源：CPython `Doc/whatsnew/3.14.rst`，https://github.com/python/cpython/blob/3.14/Doc/whatsnew/3.14.rst
- `multiprocessing.Pool` 的 worker 是 daemon（`w.daemon = True`，CPython `Lib/multiprocessing/pool.py` 3.12 分支，https://github.com/python/cpython/blob/3.12/Lib/multiprocessing/pool.py ）。daemon 进程不能再起子进程（`'daemonic processes are not allowed to have children'`，`Lib/multiprocessing/process.py`）。因此不能在**另一个 Pool 的 worker 里**再开 Pool。`ProcessPoolExecutor._spawn_process` 没有设置 daemon（`Lib/concurrent/futures/process.py` 3.12 分支第 791 行起）。在 executor worker 里嵌套 Pool 这件事我**没有实测**，结论为 UNKNOWN。

## 1. 图表库

当前版本和许可证取自 GitHub API（`repos/<r>`、`releases/latest`）。体积是从 jsdelivr 拉下单文件、本地 `gzip -9` 后测得。

| 项 | uPlot | ECharts | lightweight-charts (LWC) | Plotly.js |
|---|---|---|---|---|
| 最新 release | 1.6.32 (2025-03-14)；master 仍活跃（最近 push 2026-11-27） | 6.1.0 (2026-05-19) | v5.3.0 (2026-11-10) | v4.3.1 (2026-11-28) |
| 许可证 | MIT | Apache-2.0 | Apache-2.0，**附带署名义务**（见下） | MIT |
| 单文件体积 min / gz | `uPlot.iife.min.js` 51 KB / 22 KB | `echarts.min.js` 1.12 MB / 368 KB | `standalone.production.js` 199 KB / 62 KB | `plotly.min.js` 4.82 MB / 1.48 MB；含 scattergl 的 `gl2d` 分包 1.49 MB / 504 kB（官方表） |
| 渲染技术 | Canvas 2D | Canvas（也有 SVG 渲染器） | Canvas | SVG；`scattergl` 走 WebGL |
| 10 万到 100 万点 | 官方：冷启动 166,650 点 25 ms，之后约 100,000 点/ms 线性增长；实时流 "may begin to struggle beyond 100k in-view points" | line 系列有 `sampling`（`lttb`/`average`/`min`/`max`/`minmax`/`sum`），默认关闭。**line 系列没有官方吞吐数字：UNKNOWN** | v5.1 起有 `enableConflation`（默认关），缩小时把 <0.5 px 内的点合并。**没有官方点数上限或吞吐数字：UNKNOWN** | 官方示例演示 `scattergl` 100 万点，没写上限。**每页 8–16 个 WebGL context，约 4–8 个图** |
| 进出场标记 | 无内置标记 API。做法是单独一条只画点的 series，或用 draw hooks/plugins（demo：`points.html`、`draw-hooks.html`、`annotations.html`） | `markPoint` / `markLine` / `markArea`（line.md 引 `partial-marker`），或叠加一条 scatter 系列 | v5 的 `createSeriesMarkers(series, markers)`（原 `setMarkers` 在 v5 移走）。5.0.4 和 5.2.1 修过"大数据加标记"时的性能问题 | 加一条 `mode:'markers'` 的 trace，或用 `layout.shapes` |
| 多图联动缩放 / 十字线 | 内置 `uPlot.sync(key)` + `cursor.sync`（`setSeries`、`match`、`filters`；demo 能同步 mouseup/down，即拖选缩放） | 内置 `echarts.connect(group)`："Connects interaction of multiple chart series"；`dataZoom` 有 inside/slider/select 三种 | 同一 chart 内可开多个 **panes**，共用时间轴（v5）。跨 chart 要手写：官方示例用 `subscribeVisibleLogicalRangeChange` 加 `setCrosshairPosition`。按 logical index 同步，两边索引需对齐（依据官方示例代码，属推断） | 跨 div **没有内置联动**（函数参考页未提）。同一 figure 的子图可用 `xaxis.matches` 共享范围，`spikemode:'across'` 画贯穿十字线 |
| 实时追加 | `setData()` 整组替换；数据变化后必须调 `setData()`，不能只 `redraw()`（docs/README.md）；有 stream demo | `appendData` **只支持 scatter/lines**（以及 echarts-gl 的几种），**line 不支持**，用了 `dataset` 也不支持。line 只能 `setOption` 重新给数据 | `series.update(point)` 逐点追加，配合 `setData` 给初始数据（官方 Realtime updates 示例） | `Plotly.extendTraces`（带 `maxPoints`）、`Plotly.react` |

来源：
- uPlot README：https://github.com/leeoniya/uPlot （性能、Features、Non-Features、bench 表格。表中 Plotly.js 2.18.2 的冷启动约 655 ms，ECharts 5.4.1 约 148 ms，均为作者自测，版本较旧）
- uPlot demos：https://github.com/leeoniya/uPlot/tree/master/demos （`sync-cursor.html`、`points.js`、`stream-data.html`）；docs：https://github.com/leeoniya/uPlot/blob/master/docs/README.md
- ECharts option 文档源：https://github.com/apache/echarts-doc/blob/master/en/option/series/line.md （sampling、marker）；`en/option/component/data-zoom.md`
- ECharts API 文档源：https://github.com/apache/echarts-doc/blob/master/en/api/echarts.md （connect）；`en/api/echarts-instance.md`（appendData 及其 Notice）
- LWC README（License 一节）：https://github.com/tradingview/lightweight-charts ；NOTICE 文件同仓库
- LWC 文档源：`website/docs/release-notes.md`（5.1.0 conflation、5.0.4/5.2.1 markers）、`website/docs/migrations/from-v4-to-v5.md`、`website/docs/panes.md`、`website/examples/crosshair/sync-crosshairs.{mdx,js}`、`website/examples/data/realtime-updates.mdx`，均在 https://github.com/tradingview/lightweight-charts/tree/master/website
- Plotly "WebGL vs SVG in JavaScript"：https://plotly.com/javascript/webgl-vs-svg/
- Plotly "Function Reference"：https://plotly.com/javascript/plotlyjs-function-reference/
- Plotly xaxis 参考：https://plotly.com/javascript/reference/layout/xaxis/ （`matches`、`spikemode`）
- Plotly 分包体积表：https://github.com/plotly/plotly.js/blob/v4.3.1/dist/README.md

**LWC 许可证的附加义务**（README）："This license requires specifying TradingView as the product creator. You shall add the 'attribution notice' from the NOTICE file and a link to https://www.tradingview.com/ to the page..."。图表选项 `attributionLogo` 可满足链接要求。只在 localhost 自用时这条是否适用，属于法律解释，UNKNOWN。

**uPlot 版本风险**：npm 最新 release 是 2025-03，但 master 的 docs 里描述了新行为（如 `.u-over`、data disposal）。哪些行为已进入 1.6.32，UNKNOWN。

### 图表库小结（仅比较）

- 大数据量加多图联动：uPlot 最直接，联动内置、体积最小，但标记要自己画。ECharts 联动和标记都内置，但 line 系列不支持增量 `appendData`，也没有官方吞吐数字。
- 标记和逐点实时追加：LWC 最顺手（`createSeriesMarkers`、`update`、panes 共享时间轴），但有署名义务。跨 chart 联动按逻辑索引对齐，要求各序列时间戳一致。
- Plotly.js 体积最大（gz 1.48 MB，gl2d 分包 504 kB），WebGL context 有上限，多张堆叠图得用同一 figure 的子图，不能用多个 div。

## 2. 应用形态

| 项 | Streamlit 1.67.0 | NiceGUI v4.1.0 | Panel v1.11.1 | FastAPI 0.165.0 + 轻前端 |
|---|---|---|---|---|
| 许可证 | Apache-2.0 | MIT | BSD-3-Clause | MIT（SSE 也可用 sse-starlette，BSD-3） |
| 执行模型 | 控件交互时"your script reruns from top to bottom"；`st.fragment` 只重跑局部，`run_every` 定时重跑 | FastAPI 后端，Vue/Quasar 前端，页面加载后建 socket.io WebSocket 常连 | 基于 Bokeh server（Tornado）。1.5.0 起可原生跑在 FastAPI 上（`panel[fastapi]`） | 自己写路由；前端是静态 HTML+JS |
| 服务端推送 | 没有推送 API，靠 fragment `run_every` 轮询重跑 | WebSocket 常连，元素属性变化即推到前端；有 `ui.timer` | Bokeh server WebSocket；`pn.state.add_periodic_callback` 定时更新（文档原文："schedule updates every 200 ms"） | 原生 WebSocket（`fastapi.websockets`）；0.135.0 起原生 SSE，`fastapi.sse.EventSourceResponse`，用 `yield` 推送 |
| 长任务 | "Streamlit does not officially support multithreading in app code"；自定义线程调 st 命令需挂 `ScriptRunContext`，且属于 "not officially supported" | `run.cpu_bound` 用 `ProcessPoolExecutor`，默认 `spawn`，参数需 pickle；`run.io_bound` 用线程池 | 文档给的是 `asyncify`（asyncer）："works well for IO bound functions as well as for CPU bound functions that releases the GIL"；重 CPU 建议 Dask | `BackgroundTasks` 与请求同进程；重计算文档建议 Celery 等。也可自己用 `asyncio.to_thread` 或 `run_in_executor`（标准库） |
| 与 `xbacktest` 的 Pool 共存 | 可在线程里跑 Pool，但线程不能写 UI，结果要经 session_state 加 fragment 轮询取回（据线程文档推断） | 可以把 Pool 放进 `run.io_bound` 线程。放进 `cpu_bound` 等于在 executor worker 里再开 Pool，见 §0，UNKNOWN | 同 asyncify 线程方案（推断） | 线程或子进程（`python tools/xbacktest.py`）加 SSE/WS 推进度（推断） |
| 自带图表组件 | `st.plotly_chart` 等；自定义 JS 图走 `st.components.v1` / `v2`（1.67.0 源码里有 v2） | `ui.echart`、`ui.plotly`、`ui.highchart`（外部包），v4.1.0 起有 `ui.uplot`（只有 `options`/`data` 属性，无增量追加方法，更新即整组替换） | `pn.pane.ECharts`、`pn.pane.Plotly`、`Bokeh`、`HoloViews`、`Vega`、`Perspective` | 任意 JS 库按 `<script>` 直接引用，无需构建 |
| 可维护性 | 全 Python；每次交互重跑脚本，联动状态要靠缓存和 session_state 维持 | 全 Python 加少量 JS 逃生口；底层就是 FastAPI，可以同时挂自定义路由 | 全 Python；能力多，概念也多（param/Bokeh/HoloViews） | 两种语言，但每一层都透明，图表库可以随便换 |

来源：
- Streamlit "Working with fragments"：https://docs.streamlit.io/develop/concepts/architecture/fragments
- Streamlit "Threading in Streamlit"：https://docs.streamlit.io/develop/concepts/design/multithreading
- Streamlit 源码 `lib/streamlit/components/{v1,v2}` @1.67.0：https://github.com/streamlit/streamlit/tree/1.67.0/lib/streamlit/components
- NiceGUI README（Tech stack / Real-time communication）：https://github.com/zauberzeug/nicegui ；`nicegui/run.py`（`cpu_bound` docstring，`process_pool_start_method='spawn'`）；`nicegui/ui.py` 与 `nicegui/elements/uplot/uplot.py` @v4.1.0
- Panel "Add concurrent processing"：https://panel.holoviz.org/how_to/concurrency/index.html
- Panel "Periodically Run Callbacks"：https://panel.holoviz.org/how_to/callbacks/periodic.html
- Panel "Run synchronous functions asynchronously"：https://panel.holoviz.org/how_to/concurrency/sync_to_async.html
- Panel "Running Panel apps in FastAPI"：https://panel.holoviz.org/how_to/integrations/FastAPI.html
- Panel 源码 `panel/pane/__init__.py`：https://github.com/holoviz/panel
- FastAPI 文档源 @0.165.0：`docs/en/docs/tutorial/server-sent-events.md`（"Added in FastAPI 0.135.0"）、`docs/en/docs/tutorial/background-tasks.md`（Celery 建议）、`docs/en/docs/advanced/websockets.md`，见 https://github.com/fastapi/fastapi/tree/0.165.0/docs/en/docs

### 应用形态小结（仅比较）

- 推送：NiceGUI、Panel、FastAPI 都是真推送（WS/SSE）。Streamlit 只能定时重跑，文档也不支持应用内多线程，不适合"长回测加实时追加"。
- 长任务：NiceGUI 有官方的 `run.io_bound` / `run.cpu_bound`。Panel 官方路线是 asyncify 或 Dask。FastAPI 全靠标准库自己接。三者都可以把 `xbacktest` 的 Pool 放在线程里跑，主进程不阻塞。
- 图表接入：要用 uPlot 或 LWC 并控制联动和增量追加的话，FastAPI 加 `<script>` 最直接。NiceGUI 有 `ui.uplot`/`ui.echart`，但增量追加要整组替换或用 JS 逃生口。Panel 有 ECharts/Plotly pane，没有 uPlot/LWC pane。

## UNKNOWN 汇总

1. ECharts line 系列和 LWC 在 10 万到 100 万点下的官方吞吐数字（两家文档都没给）。
2. uPlot master 文档里描述的行为有哪些已进入 1.6.32 release。
3. 在 `ProcessPoolExecutor` worker（NiceGUI `cpu_bound`）里嵌套 `multiprocessing.Pool` 是否可行（源码看不出禁止，未实测）。
4. LWC 署名义务对纯 localhost 自用是否适用。
5. NiceGUI `ui.uplot` / `ui.echart` 每次更新的传输量（是否对大数组做 diff），未查源码细节。
