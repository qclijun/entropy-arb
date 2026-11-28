---
Status: accepted
---

# 跨所价差回归可视化：aiohttp + 免构建前端 + uPlot，回测重跑走子进程

跨所价差回归要做一个本机可视化界面，覆盖四类用途：回测结果浏览、近实时监控、采集健康、交互调参。使用者只有一人，只在 localhost 访问，第一阶段只读。规则只有一份，在 `entropy_arb.cross.sim`，界面、回测和日后的交易都要用它，所以后端必须是本仓库里直接 import 它的 Python 进程。

据此定为：**aiohttp.web 服务 + 免构建静态前端 + uPlot**。单配对详情在服务进程里现算；全量重跑另起子进程运行 `tools/xbacktest.py`。服务以 systemd user service 常驻，只监听 `127.0.0.1:8765`。（2026-11-28，wayfinder 票 `cross-spread-viz/03`；依据见该地图 `assets/01-cost.md`、`assets/02-survey.md`。）

## 决定

- **应用形态**：用 `aiohttp.web`（已在 `requirements.txt` 里，不加新依赖）提供 JSON、WebSocket/流式推送和静态文件。前端是 HTML/JS，用 `<script>` 引入，不需要构建步骤。
- **图表**：只用 uPlot（1.6.32，MIT）。多图联动用 `uPlot.sync`。进出场标记用只画点的 series，按 revert/stop/time 区分。实时更新每 10 s 调一次 `setData` 整组替换。表格用普通 HTML，不引入第二个图表库。
- **规则复用**：把 `load_quotes` 和单配对回测这一步从 `tools/xbacktest.py` 移进 `entropy_arb/cross/`，CLI 和界面都只 import 这个包。**前端不计算任何派生数**（价差、中枢、偏离、盈亏），只负责画。
- **进程模型**：单配对详情（全历史约 0.6 s）在服务进程里用 `asyncio.to_thread` 计算。全量重跑由服务进程起子进程运行 `tools/xbacktest.py --out <path>`：结果连同参数写成 JSON，放在 `logs/xviz/runs/<run-id>/`，进度按行打印到 stderr。同一时刻只跑一个任务，可以取消。服务进程里不开 `multiprocessing.Pool`。
- **代码位置**：服务端在 `entropy_arb/xviz/`，静态文件在 `entropy_arb/xviz/static/`，uPlot 的 js/css 放进仓库，不走 CDN（本机出网要经代理）。入口是 `tools/xviz.py`。
- **部署**：unit 文件为 `deploy/systemd/entropy-xviz.service`，`enable --now` 常驻，`Restart=on-failure`，`Nice=10`（重跑时不跟 `entropy-xcollect` 抢 CPU）。只监听 `127.0.0.1:8765`，远程用 `ssh -L 8765:127.0.0.1:8765`。页面没有登录，所以**不**监听 tailscale 或其他网卡。

## Considered Options

- **FastAPI + uvicorn**：主要好处是路由校验和自动文档，单用户本机用不太上，还要新加 fastapi、uvicorn、pydantic 三个依赖。
- **NiceGUI**：底层就是 FastAPI，但 `ui.uplot`/`ui.echart` 每次更新都整组下发，要控制联动和增量追加还得写 JS 绕过去，最后两种语言的成本照样要付。
- **Streamlit**：每次交互都整页重跑，没有推送，官方文档也说不支持在应用代码里开线程，不适合长回测加实时追加。
- **Panel**：没有 uPlot/LWC pane，概念层次多。
- **lightweight-charts**：跨图联动要按逻辑索引对齐，而采集数据有断档（如 11-20、11-21），对不齐；还附带 TradingView 署名义务。
- **ECharts**：gz 后 368 KB，是 uPlot 的 17 倍；line 系列不支持 `appendData`。
- **Plotly.js**：体积最大；每页只有 8–16 个 WebGL context；跨 div 不联动。
- **服务进程内开 Pool**：`.venv` 是 Python 3.12，默认 `fork`，在已有事件循环和线程的进程里 fork 有风险；重跑一旦崩溃，界面也会跟着挂。改成子进程既隔离又能直接复用现有 CLI。
- **Grafana 或纯静态报告**：用户已经否决。外部技术栈调不到 `sim.py`，规则就会出现第二份。

## Consequences

- 开发地图的验收条件：`entropy_arb/xviz/` 和从 xbacktest 移进 `entropy_arb/cross/` 的模块要加入 `scripts/check.sh` 的 mypy 范围。
- 前端是 JS，不在 pytest/mypy 覆盖范围内。正因为如此才定下「前端只负责画」：所有数字都由 Python 算好、可测，JS 只做展示。
- `tools/xbacktest.py` 新增 `--out`。重跑结果保留多久、要不要和派生数据缓存合并，由票 04 决定。实时数据怎么拿到由票 05 决定，但不能违反本 ADR 的只读边界。
- **只读边界**：第一阶段服务进程没有任何下单或写交易所的路径，也不控制任何 systemd 服务（包括 `entropy-xcollect`）。日后接交易要另写一份 ADR，本 ADR 不预留接口，只保证不排除这条路。
