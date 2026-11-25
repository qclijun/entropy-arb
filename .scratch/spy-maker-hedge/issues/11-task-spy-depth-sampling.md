# SPY 双所只读盘口与成交采样

Type: task
Label: wayfinder:task
Status: resolved
Assignee: qclijun (Claude, 2026-11-25)
Parent: [规划 SPY 跨平台挂单对冲策略](../map.md)
Blocked by: 

## Question

用公开只读接口持续采样 Arcus SPY 永续（市场 23）与 Lighter RH SPY 永续（市场 26）的盘口深度与公开成交，覆盖开市、盘外与周末时段；据此给出 `max_opening_wear_usd`、`max_batch_hold_sec`、普通改价最小幅度与最短间隔、1 分钟波动阈值、基差偏离阈值的建议值，并记录样本路径、时段覆盖与关键分布。

## Context

[风险门禁决定](07-decide-risk-escalation.md)把这几项定为“采样后定值”；配置为空时不允许实盘开仓。参照 Ondo 地图[工作日数据任务](../../ondo-lp-maker/issues/04-task-weekday-data.md)的保活采样做法。预估磨损按[报价决定](05-decide-quote-entry-exit.md)的四笔保守口径计算。只读公开数据，不连接账户、不下单；本票产出建议值，最终取值仍由用户确认。

## Comments

- 2026-11-15 08:47 UTC：采样工具与保活就位。`tools/spy_depth_sampler.py`（只读公开接口）三个子命令：`sample` 每分钟两所分桶深度、`analyze` 用两所 1m K 线算基差与波动、`wear` 现场按 05 票四笔口径估算磨损。systemd 用户服务 `spy-depth-sampler.service` 已 enable 并运行，数据写 `logs/spy-depth.csv`（gitignore），日志 `journalctl --user -u spy-depth-sampler`。
- 已用 7 天 K 线（2026-11-08 ~ 11-15，两所对齐 10,061 分钟）算出与深度无关的分布：基差中位 −8.93 bps，|偏离中位| p99 8.36 / p99.5 9.34；|1m 变动| p99.5 全域 10.38、RTH 13.81、盘外 8.26、周末 8.85 bps；基差穿越中位间隔 p90 12 分钟。现场磨损 $2,000/侧 约 $0.60（2.25 bps Arcus 退出费 + 约 1 bps RH 价差）。
- 建议值**初版**：`max_opening_wear_usd` $2.00、`max_batch_hold_sec` 900 s、改价最小幅度 2 bps、最短间隔 60 s、1 分钟波动阈值 14 bps、基差偏离阈值 10 bps。证据与保留见 [采样证据](../assets/spy-sampling-2026-11-15.md)。
- 覆盖核查：新增 `coverage` 子命令（按时段统计两所同时采到的分钟数、列出缺口、超过 `--max-age-min` 时退出码 1）。2026-11-15 13:10 UTC 实测：两所同时 61 分钟，全部周末盘外；RTH 0、工作日盘外 0；缺口 09:02 → 12:27 UTC 共 204 分钟（服务被停 + 主机重启）。该缺口是深度样本，两所都不提供历史 L2 快照，无法补采；价格类指标由 1m K 线覆盖，不受影响。
- 2026-11-24 本票保持 open：深度采样当前只覆盖周末盘外（11-15 08:47 UTC 起），还缺至少一个完整 RTH 与一个工作日盘外时段；反向 maker 成交时延需靠 09 的记录回放。覆盖满足后复核上表并 resolve。
- 2026-11-25：覆盖满足（RTH 388 min、工作日盘外 822 min）。新增 `depth-wear` 子命令（按时段从深度 CSV 估四笔磨损，测试 `tests/test_spy_depth_sampler.py`），并用 14 天 K 线复核。用户确认：1 分钟波动阈值改为 24 bps，其余五项不变。定值写入仓库根 `spy-maker.params.yaml`（测试 `tests/test_spy_params.py` 保证六项齐全且为正）。

## Answer

定值见 [`spy-maker.params.yaml`](../../../spy-maker.params.yaml)，证据见[采样证据 · 2026-11-25 复核与定值](../assets/spy-sampling-2026-11-15.md)。

| 参数 | 值 |
| --- | --- |
| `max_opening_wear_usd` | $2.00（按 `capital.base_usd` $1,000 写，随 `side_usd` 同比缩放） |
| `max_batch_hold_sec` | 900 s |
| 普通改价最小幅度 `min_reprice_bps` | 2 bps |
| 最短重报价间隔 `t_min_rest_sec` | 60 s |
| 1 分钟波动阈值 `vol_1m_bps` | 24 bps |
| 基差偏离阈值 `basis_dev_bps` | 10 bps |

反向 maker 成交时延、排队位置无法由只读采样得到，留给执行图 07（回放门）与 10（沙盒与最小单）。
