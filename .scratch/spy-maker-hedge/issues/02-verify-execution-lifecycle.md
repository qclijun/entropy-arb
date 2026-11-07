# 核实 maker 成交与 RH 对冲接口保证

Type: research
Label: wayfinder:research
Status: resolved
Assignee: qclijun (research agent: spy_execution)
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by:

## Question

官方接口对 Arcus post-only、改撤单、部分成交事件、成交标识、累计成交、订单状态查询与断线补查，以及 RH IOC/市价保护、部分成交、reduce-only、幂等标识和限频，分别提供哪些保证与限制？结合当前引擎基线，哪些保证能够支撑逐笔对冲、未知发单结果核对及重启恢复，哪些需要新能力或验证？仅查公开事实，不连接账户、不发单。

## Comments

- 已先认领；新上下文 research agent 在隔离克隆 `/tmp/entropy-spy-execution-tt6KrW` 工作。
- [引擎核对证据](../assets/engine-baseline.md) 是本地源码基线，不能据此推断平台能力上限。
- 研究分支：`research/spy-execution-2026-11-07`；资产路径：`.scratch/spy-maker-hedge/research/spy-execution.md`。只提交研究资产、推送分支、不创建 PR 或合并。

## Answer

官方资料确认 Arcus ALO/post-only、改单语义、成交标识及累计量、订单快照与历史查询；撤单受理确认不等于最终已撤。RH IOC 可设价格边界、会取消未成交余量，不能作为全成保证。不同环境的账户与端点必须明确区分。

永久幂等、完整断线补发、状态查询滞后上界仍 UNKNOWN；不能据此设计超时盲重发或依赖 WS 单独恢复。现有终态累计 future 不是 maker 增量成交驱动，后续由[决定分笔对冲与异常恢复状态模型](06-decide-fill-hedge-recovery.md)决定实现契约。

研究事实与来源详见[接口保证研究资产](https://github.com/qclijun/entropy-arb/blob/7995ca7037d5ccf4f17a5c23de4aa2de4280218f/.scratch/spy-maker-hedge/research/spy-execution.md)。独立研究分支已推送：`research/spy-execution-2026-11-07`；提交 [`7995ca7037d5ccf4f17a5c23de4aa2de4280218f`](https://github.com/qclijun/entropy-arb/commit/7995ca7037d5ccf4f17a5c23de4aa2de4280218f)。未开 PR、未合并。
