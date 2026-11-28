# 调研图表库与应用框架

Type: research
Label: wayfinder:research
Status: open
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
