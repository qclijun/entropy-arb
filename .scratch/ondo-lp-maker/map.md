# 规划 Ondo 流动性池挂单 × Lighter 对冲策略

Label: wayfinder:map

## Destination

形成可交给开发的规格，分两层：①可复用执行核心（Ondo 场所适配层、maker 挂单生命周期、库存/对冲调度、账本、奖励份额估算）；②首个策略配置：SNDK 周末挂单 × 对冲（对冲场所经比较后决定，Lighter Core 为候选之一）。挂单、库存、风控、验证门槛均有明确决定；本地图不实施交易代码、不连账户、不下单。

## Notes

- 起点文档：`docs/strategies/ondo-lp-maker-weekend.md`（研究版，2026-11-08 审核）；工具 `tools/ondo_lp.py`；深度样本 `logs/ondo-depth.csv`；Lighter 分钟数据 `logs/minutes-lighter-SNDK.csv`。
- 本地 Markdown 是 canonical tracker：子票在 `issues/`，依赖写在 `Blocked by`；前沿 = 按编号取 open、无 Assignee、依赖全部 resolved 的票。认领即填 Assignee。
- 已由用户确认（2026-11-08）：不设经济门槛，无论预期收益多少都进入开发，目的是为以后的激励/套利活动沉淀可复用能力。
- 已由用户确认：执行核心由本地图先定，[规划 SPY 跨平台挂单对冲策略](../spy-maker-hedge/map.md)之后对齐；对冲触发方式（逐笔 / 库存超限）属于策略层参数，不写死在核心里。
- 已由用户确认：Ondo Perps 与 Lighter Core 账户均已就绪，非美限制已满足；准入只需核实 API 与保证金规则。
- 已由用户确认（2026-11-08）：有可交易 TradFi 永续（如 SNDKUSDT）的 Binance 账户，费率 maker 0%、taker 0.075%（7.5 bps）。
- 工作日挂单在范围内，但排在周末方案之后，可独立否决。
- 审核发现（决策票须处理）：k 未公开，挂在 3–5 bps 的奖励可能远低于按带内同分的估算；周末持有的库存面临跳变（研究显示关键时点是周日 20:00 ET，不是周一开盘），"开盘前撤单"不处理库存；当前没有 Ondo 下单通路；深度采样已改为 systemd 服务 `ondo-depth-sampler`（2026-11-08）。
- 每次会话调用 `grilling` 和 `domain-modeling`；外部事实用 `research`。先核对 `GLOSSARY.md` 的"挂单激励"与"挂单对冲"两段。
- 研究使用 `research/ondo-*` 分支，只提交研究资产（`.scratch/ondo-lp-maker/research/`，需 `git add -f`），推送但不开 PR、不合并。每个会话最多解决一张非研究票。

## Decisions so far

<!-- 一行一张已关闭票：摘要 + 链接；答案只存票内 -->

- [核实 Ondo Perps 交易 API 与保证金规则](issues/01-verify-ondo-trading-api.md)：可程序化交易（REST+HMAC，post-only 遇撮合即拒，无改单，WS 不补发）；挂单按每市场 max(买, 卖) 占保证金；周末 oracle 为 impact 价 EMA，可能被我方挂单推动；限频 1 次/秒还是 30 次/秒未定。
- [核实流动性池计分细节与合规边界](issues/02-verify-lp-scoring.md)：k 未公开、无法从公开数据推断；周结果与份额不公开，只能看自己账户的历史；单边可计分，买卖分开计分，距离按盘口 mid 算；spoofing 无定义和阈值，奖励可扣回；禁止多账户刷奖励；公开 schedule API 已列出 W3 预算。
- [比较并核实 SNDK 对冲场所候选](issues/12-verify-hedge-venue.md)：六个候选周末都能交易；Binance 最深最便宜，但用 USDT 计价，费率和准入未知；tradexyz 周末定价与 Ondo 同构；Lighter Core 0 费；entropy 太薄；Coinbase 无数据。持有到周一开盘的对冲误差 p90 为 6–17 bps，样本不足以排序。
- [核实周末对冲条件与周一开盘基差风险](issues/03-verify-weekend-hedge.md)：Lighter Core 周末可以对冲（价差 0.73 bps、0 费）；真正的跳变点是周日 20:00 ET 切回 Pyth 隔夜价，未对冲库存变动中位 |290| bps，对冲后的基差变化中位 |2.7| bps；Ondo 一直比 Lighter Core 低约 8 bps。
- [决定执行核心模块边界](issues/05-decide-core-seams.md)：新建核心包，不改造现有 taker 引擎；策略是纯函数，输出每侧期望挂单和对冲目标量；成交以 REST 按 fill id 去重为准；同侧重挂先撤后下；账本是 SQLite 只追加事件表，只推导净库存；风险按"已成交 + 未终态挂单"最坏情况算；SPY 工单 08 改为对齐本核心。
- [决定挂单规则](issues/06-decide-quote-rules.md)：首版只挂周末，SNDK 双边各一张 post-only 单；挂在 0–5 bps 带内、比最优价至少差一档，前方他人深度 ≥ impact 数量，避免自我影响周末 oracle；超出容差带才跟价，位置失效立即撤单；库存到上限只停加仓侧；越过依赖 11 关闭，11 答复冲突时重开。
- [计算周日切换时点盘口深度与 Ondo 资金费历史](issues/13-task-switch-depth-funding.md)：周日 17:00 EST 起（切换前 3 小时）Ondo 三个市场 0–5 bps 深度中位降到平时的 13–20%，20:00 时较薄一侧只剩 $0.1–2k（仅一次样本）；Lighter Core 深度没有采样；Ondo 工作日资金费固定在 0.063 bps/h，SNDK 每个周末合计 −15 到 +18 bps（Lighter Core 为 −1 到 +4），跨所净资金费与对冲误差同一量级。
- [决定对冲场所、库存与对冲规则](issues/07-decide-inventory-hedge.md)：只用 Lighter Core，逐笔对冲（WS 先触发、REST 核对，按基础币数量对齐，IOC 限 mid ± 5 bps）；新增持仓上限 $15k 控制停挂加仓侧，库存上限即对冲死区；周日只撤单、带已对冲两腿过切换，下一交易日用 Ondo maker 平仓，15:30 ET 用 taker 兜底。
- [决定风控与 kill switch](issues/08-decide-risk-killswitch.md)：四级动作 L1 暂停市场（自动恢复）/ L2 停止挂单 / L3 强制平仓 / HALT，任何一级都不拦对冲；对冲失败或周日 19:45 ET 未确认对冲时，Ondo 只减到与 Lighter 匹配；周亏 $100、累计 $300；两所各按 40% 占用备资金，超过 60% 进 L2，强平即 HALT；`decide` 增加平仓目标量；L2 及以上推送 Telegram。
- [决定小额实盘验证、奖励校准与停止条件](issues/10-decide-validation.md)：上线前须过三道门：故障注入回放、Ondo 沙盒、Lighter $10 实单；只做 SNDK 周末，先 $2k 跑 1 个周末，再 $5k 跑 3 个周末；每周二用 k 网格回算奖励，多周可行区间取交集；停止条件只看安全与正确性，经济停止条件取消；四条条件全部满足才扩大，先加单量再加市场；周二出分项周报。
- [保活深度采样并复算工作日成交与奖励](issues/04-task-weekday-data.md)：工作日竞争深度约为周末的 1/3（SNDK $62k vs $207k），按同分估算，SNDK 工作日奖励约 $472/周，周末约 $63；工作日成交成本对 mid 新鲜度口径极其敏感（SNDK 3 bps：−$60 至 −$404/周）；定时运行遇 11-10 断网失败，已手动重跑。
- [决定工作日是否挂单](issues/09-decide-weekday-quoting.md)：工作日不挂单，只挂周末；工作日奖励上界约 $472/周，但成交成本的符号定不下来，按时段只有盘后 markout 为正；10 的校准完成并测出实盘 markout 后，或周末无法再扩量时重新评估。
- [向 Ondo 确认限频、挂单与计分规则](issues/11-task-confirm-rate-limits.md)：Ondo 答复按 06 规则挂单不违反 spoofing/layering（2026-11-13，原文待补）；其余问题不问，限频按 30 次/秒、以 429 为准，最小名义额 $10，两侧各半预算、切换时刻和 impact 数量按文档/数据；06 规则 9 与 10 扩量条件 3、4 解除。

## Not yet specified

- 每周二公告后合格市场与预算变化时，如何重新选标的、调参（可能需要每周例行流程）。
- 交易量池、持仓池作为挂单副产品，是否需要显式纳入挂单或持仓决策。

## Out of scope

- 交易代码实现、账户连接、下单与实盘部署（本地图只出规格；小额实盘的门槛在规格内定义）。
- 为交易量池或持仓池单独建策略：原文档已判定每 $ 收益低于成本。
