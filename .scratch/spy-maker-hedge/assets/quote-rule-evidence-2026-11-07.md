# SPY 报价规则：官方事实核对

核对时间：2026-11-07 03:51 UTC（台北 11:51）。只读公开资料；未连账户、钱包或交易端点，未修改主工作区或 Git。

## 1. 积分时段、做市质量和排除规则

来源：[Arcus — Introducing Arcus Points](https://www.arcus.xyz/blog/introducing-arcus-points)。本次 curl 直接取得当前完整 HTML，解析正文；引用范围为 `/tmp/entropy-arcus-points.txt` 第 40–64 行（不是依赖旧笔记）。

- 当前 RWA 类别本身有加成；RWA perpetual 的盘外时段另有加成。官网将正常时段定义为美国交易日 04:00–20:00 ET（包含盘前/盘后），盘外加成窗口为 20:00–次日 04:00 ET，另含周末以及相应市场有报价的美国市场假日。
- 时区明确为美国东部时间 ET，并自动处理夏令时；不能全年按固定 EST 或固定台北偏移表达。官网同时声明加成类别会调整。
- 官网泛指交易参与计分，盘外措辞为“更多”积分。因此盘外窗口是加成窗口，不能当成唯一计分窗口；这一区分是结合 Trade 与 boost 两段的文本判断，不是逐时段积分保证。
- 做市明确鼓励紧报价、深度和持续性；交易计分考虑多种因素，并非仅按成交量，因素可调整。
- wash trading、self-matching、deliberate clustering、反复存入/交易/提出的 rapid churning，以及其他检测到的 gaming，会减分或不计分。欺诈或违反条款可被裁量扣分。未由此推断真实跨平台对冲当然违规。
- Robinhood Wallet 的该项加成限经 Arcus 执行的 spot swap，不能套用到 SPY perp。

**UNKNOWN（此公告未公布）**：最低挂单驻留时间、报价刷新频率上下限、紧度/深度/持续性的数值门槛、各因素权重、加成倍数、SPY 单位成交量或未成交挂单产分率。没有估算积分兑现价值。这里是限定页面的未发现，不是断言所有公开规则永久不存在。

## 2. place / modify 的直接事实

来源：[Place order](https://docs.arcus.xyz/api-reference/exchange/place-order.md)、[Modify order](https://docs.arcus.xyz/api-reference/exchange/modify-order.md)。直接下载的 OpenAPI 文档版本标注 `openapi-2026.11.06`。读取边界为 place 第 13–17、145–155、1048–1061 行；modify 第 13–31、1078–1083 行。未扩展到其他执行票。

- `ALO` 是 Add Liquidity Only/post-only；会跨盘口吃流动性的 post-only 单被 `POST_ONLY_WOULD_CROSS` 拒绝。ALO 改单不会主动吃单。本地报价检查不能代替引擎结果。
- 改单保留 orderId、createdAt 与已有成交状态。`quantity` 是包含已成交量的新总数量；不是新增量，也不是单独的剩余挂单量。
- 同价减量保留队列优先级；改价或增量重新排到队尾。因此刷新有排队位置成本，不能把任何改单都视作无成本保持排序。
- place 常见 `202` 只表示已转发引擎；应由 orders / userFills 识别最终订单与成交结果。modify 也有异步的 202/200 语义。
- 当前 modify 直接正文明确：到达撮合引擎的每次改单先发同 orderId 的 `CANCELED/MODIFY_CANCELED`（旧价格/数量），再发新状态；引擎拒绝新参数时原单也被移除，但 HTTP 400 参数拒绝保留原单。新总数量不大于已成交量会触发 `MODIFY_SIZE_ALREADY_FILLED` 并撤掉原单。刷新可能与成交交错，不能拿旧 filledSize 当永恒快照，也不能把请求收到等同于已经挂上。
- ALO 改单走如撤单的高优先路径，可能先于其目标初始挂单被处理，出现 `ORDER_NOT_FOUND_FOR_MODIFY` 并短暂缓冲。这里只记录规则，不设计状态机或重试参数。

## 3. 获取与冲突边界

按要求先用 Context7：解析得到 `/websites/arcus_xyz`（官方来源信誉 High），再查询订单规则。Context7 返回的某段 testnet changelog 摘要声称非跨价改单仅一条更新，与本次直接 modify 端点正文的两条更新描述冲突；本笔记以当前直接指定端点为依据，保留此冲突，不据摘要推导实现。内置 web.open 三个 URL 均失败，随后以 curl 成功只读取得三份官方原文；无须改代理/系统配置。

旧研究仅读取 `spy-economics.md` 66–78 行、`spy-execution.md` 13–16 行；未重查市场目录、准入、公司行动、资金费或流重启。

原始证据：
- `/tmp/entropy-arcus-points.html`；SHA256 `95e53359f743b5ac2c9a6e89119e8a2ddc1ae37f2c1d4e723d5d366b202c670a`
- `/tmp/entropy-arcus-points.txt`（从同一 HTML 解析）
- `/tmp/entropy-arcus-place-order.md`；SHA256 `ac670edbf0469330db3186db8930408dfe91e9b72d610d039ea0d1a2c603eb58`
- `/tmp/entropy-arcus-modify-order.md`；SHA256 `33d598629bf763f07c9745c4ee100158c6dcdbc1cfec3bbb82514cea644cf39f`

交接：本次目标是为报价进入/退出决策提供少量官方约束。已核实加成窗口、计分质量与排除规则，以及 ALO、总数量改单和队列规则；未为用户选择策略或阈值。未提交或推送，工作区保持只读。验证为当日直接抓取官方页面并与 Context7 交叉比较；唯一明显资料缺陷是 Context7 事件摘要与端点正文冲突，已保留。下一步可据上述约束继续 grilling；最低驻留、刷新频率、积分权重和倍数仍为 UNKNOWN，不能填入猜测数字。证据及读取边界均在本文件。
