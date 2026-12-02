# 04: B 顺序下单执行与单腿处理

**What to build:** 实盘执行层，腿下单顺序封装成可替换函数。开仓：lighter IOC（上限 = 决策深度成交价 + 3bp）→ 等 `place()` 返回量与均价 → arcus IOC 同量（上限 10bp）；重算预期收益，不足阈值也对冲并记 `degraded`。arcus 失败：2s 内重试 ≤ 3 次、每次放宽 5bp，仍失败则 IOC 平 lighter 多出部分、停机。平仓同序，lighter 部分成交进入 `closing` 逐拍重试，60s 告警。用伪造场所（可编排成交 / 部分成交 / 拒单 / 限流 / 时延）做测试。

**Blocked by:** 02, 03

**Status:** done (2026-12-02)

- [x] 伪造场所测试：lighter 未成→不开仓；lighter 部分→arcus 跟实际量；arcus 拒 3 次→补平 + 停机；平仓部分成交→closing 重试
- [x] 数量按两场所步长取整（lighter ANT 0.0001，最小 0.1 / $10；arcus 最小 $5）
- [x] 账本记录每腿 coid、请求价、成交量、均价、耗时
- [x] 实盘需 `mode: live` 且 `--confirm-live`

## 来自 11 的结论（2026-12-02）

- arcus 盘口新鲜度不能用本地收帧时间，也不能只用帧内 `contents.timestamp`（那是该市场最后变动时间，安静市场会虚高）。用 socket 时钟 = max(最新 `contents.timestamp`, 已回 pong 的 ping 的发送时间)：应用层 `{"type":"ping"}` 的 pong 与盘口帧同序排队（33 市场积压 socket 上两者一起涨到 22s，相关 1.00），pong 回来即证明该 socket 已送达到 ping 发出时刻。实现见 `entropy_arb/cross/venues.py` `ArcusFeed`（`on_raw` / `ping_target` / `_ping_loop`）。
- arcus ws 有**按 IP 共享**的消息限额，超额回 `{"type":"error","message":"Message rate limit exceeded"}`（每条 ping 恰得 pong 或该错误之一）；订阅消息也计入。本机两采集器各 ≤ 2 ping/s 时另一 socket 2/s 无拒绝；68/s 大量拒绝。实盘程序与采集器同机，ping / 订阅都要算进这个预算，且必须处理该错误帧（被拒的订阅 = 没有盘口）。
- 局限：pong 只证明网关→本机已送达，撮合→网关上游积压看不见；pong 用本地钟、盘口用 arcus 钟，本地钟偏快则 age 偏小；限额错误不带 id，被拒的订阅不会自动重试，实盘需自己确认订阅成功（收到 `subscribed` 快照）再交易。

## 结果（2026-12-02）

实现：`entropy_arb/cross/execute.py`（`size` / `Executor` / `Trader`），`tools/xlive.py` 实盘接线（`check_mode` / `require_flat` / `adapter`），`live.Pair` 拆成 `signal` / `opened` / `closed`（纸面 `step` 仍逐拍复现回放，`tests/test_cross_live.py` 不变通过），`sim.exit_pnl` 抽出供两路共用。**本会话未下任何真实订单**；实盘接线只验证到类型检查与门槛测试。

- 腿顺序：`Executor(first, second)`，配置 `first: lighter`；换序只改配置。参考价 = 本拍（成交拍）深度成交价，与纸面/回放成交拍一致；spec 写的是“决策深度成交价”，这里有意取成交拍（决策拍晚 1s，已过时）。
- 开仓：first IOC 上限 3bp → second 跟 first 实际成交量，上限 10bp，失败每次 +5bp，最多 3 次重试且第一次尝试后 2s 内（`RETRY_SEC`）才发新重试；仍差 > 一个步长 → first 反向 reduce-only IOC（上限 30bp）平多出部分 → `Halt`。不足一个步长的差（lighter 0.0001 网格对 arcus 0.001 网格的取整残余）不算对冲失败。
- 每腿 IOC：`place()` 返回后轮询 `query_order` 直到终态，返回后 5s 未终态 → 记账后 `Halt`（仓位未知）。窗口从 `place()` 返回起算（lighter 的 place 自己可能等到 10s）。`VenueError`（可能已到场所）按 UNKNOWN 轮询而不重发；查询本身报 `VenueError` / `RateLimited` 时继续问。
- arcus 4xx：`ArcusError` 改为 `VenueRejected` 子类（同 `OndoError` 先例；5xx / 传输仍是 `VenueError`），故 arcus 拒单走“放宽重试 → 补平 → 停机”，而不是被当作未知、5s 后不补平就停机。maker 侧只 `except VenueError`（仍捕获），`hedge.py` 是唯一区分 `VenueRejected` 的调用方且不用 arcus。
- 均价：arcus `query_order` 不给均价，按限价记、`leg` 事件 `avg_est=True`（最差价，待 05 用成交回报对账）；lighter 用场所均价。
- `degraded`：开仓事件记 `edge_bps`（决策拍偏离 − 决策拍价差 − 往返费）与 `edge_filled_bps`（再扣 first 腿实际滑点）；后者 < entry 记 `degraded=True`，仍对冲。开仓事件另记 `decided_t` / `decided_mid` / `center`，可与回放逐笔比对。
- 平仓：同序 reduce-only；first 部分成交 → `closing`，之后每个有盘口的拍子都继续平剩余（不看规则信号），超 60s 写一次 `alert`；全部平完写 `round`（xa/xb 为各腿成交均价，`usd` 按实际成交量 × first 腿开仓价，不按配置名义）。second 跟不上 → `Halt`。
- `Halt` 由 `Trader.tick` 记 `halt` 事件（原因、q1/q2、规则状态）后上抛，xlive 退出循环。
- 启动：任一场所有仓位即拒绝启动（恢复/对账属 05）。coid 前缀 `xl<启动秒>`，换账本也不与旧单重名（arcus 按 clientId 查历史）。

测试：`tests/test_cross_execute.py` 29 个（伪造场所可编排成交 / 部分成交 / 拒单 / 限流 / 挂起 / 丢失应答 / 迟到 / 查询失败 / 无均价，伪造时钟），`tests/test_spy_venue_arcus.py` 加 4xx→`VenueRejected`、5xx→UNKNOWN。`scripts/check.sh`（pytest + mypy）：666 passed, 1 skipped，mypy 47 文件无错（新增 `entropy_arb/cross/execute.py`）。纸面冒烟：`xlive --paper` 25s，warm 7067 拍、center 正常、`stop` 正常；`--confirm-live` + `mode: paper` 被拒（exit 1）。

变异证明（`/tmp/mut04.sh`：sed 改一行 → 以 `PYTHONDONTWRITEBYTECODE=1` 跑 `tests/test_cross_execute.py tests/test_spy_venue_arcus.py` → 还原；45/45 被杀，行号为最终代码）：

| # | 位置 | 变异 | 失败的测试 |
|---|---|---|---|
| M1 | execute.py:54 | 步长 max→min | trader_opens_on_lighter_first… |
| M2 | :55 | 删 min_qty 条件 | size_lands_on_both_grids… |
| M3 | :55 | 删 min_notional 条件 | size_lands_on_both_grids… |
| M4 | :82 | 上限方向取反 | second_leg_follows… |
| M5 | :82 | 取整朝外 | second_leg_follows… |
| M26 | :88 | post_only=True | second_leg_follows…（IOC 断言） |
| N1 | :93 | VenueError 当拒单 | hedge_whose_answer_was_lost… |
| N14→删 | :99 | `or st` | 存活 → 删除该代码（无需求） |
| N2 | :100 | 查询异常不捕获 | failed_queries_are_asked_again… |
| N3 | :102 | 窗口从下单前起算 | settle_window_starts_when_place_returns |
| N5 | :106 | 无均价不回落限价 | venue_without_an_average… |
| N4 | :111 | avg_est 恒 False | venue_without_an_average… |
| M6 | :113 | 未终态不停机 | leg_whose_outcome_never_settles_halts |
| M8 | :123 | 不重试 | refused_hedge_widens… |
| N6 | :125 | 足量后仍重试 | second_leg_follows… |
| M7 | :128 | 删 2s 窗口 | hedge_gives_up_after_its_window… |
| M9 | :131 | 不放宽 | refused_hedge_widens… |
| N7 | :138 | 残余阈值→0 | sub_step_residue… |
| M10 | :143 | `<=0`→`<0` | nothing_filled_on_the_first_leg… |
| M11 | :145 | 跟请求量而非成交量 | second_leg_follows… |
| M12 | :147 | 不补平 | refused_hedge_widens… |
| M13 | :151 | 补平方向错 | refused_hedge_widens… |
| M14 | :152 | 补平非 reduce-only | refused_hedge_widens… |
| M15 | :158 | 平仓非 reduce-only | close_goes_first_leg_first… |
| M16 | :162 | 平仓跟不上不停机 | close_the_second_leg_cannot_follow_halts |
| M17 | :191 | 腿方向取反 | trader_opens_on_lighter_first… |
| N10 | :205 | 不记 halt | halt_is_logged… |
| N8 | :212 | closing 期间不重试平仓 | partial_close_keeps_closing… |
| M18 | :213 | 告警可重复 | partial_close_keeps_closing…（alert 恰 1 条） |
| M19 | :214 | 60s→0 | partial_close_keeps_closing…（closing_sec > 60） |
| M20 | :230 | 不足最小量也下单 | open_too_small_or_unfilled… |
| M21 | :234 | 未成也记开仓 | open_too_small_or_unfilled… |
| M23 | :238 | 滑点符号取反 | trader_opens_on_lighter_first… |
| M22 | :244 | degraded 用决策边际 | open_whose_first_leg_slipped…degraded |
| M24 | :256 | 部分平仓不减量 | partial_close_keeps_closing… |
| M25 | :258 | 部分平仓即记 round | partial_close_keeps_closing… |
| N11 | :263 | usd 用配置名义 | partial_close_keeps_closing… |
| N12 | live.py:54 | edge 价差项符号 | trader_opens_on_lighter_first… |
| N13 | venue_arcus.py:72 | ArcusError 回到 VenueError | test_place_202_ws_confirmation_race_http400… |
| X1 | xlive.py:110 | any→all | live_refuses_to_start_with_a_position… |
| X2 | :117 | 删 `not confirm_live` | real_orders_need_both…[paper-True-True] |
| X3 | :118 | 删 `not paper` | real_orders_need_both…[live-True-True] |
| X4 | :118 | 删 `confirm_live` | real_orders_need_both…[live-False-False] |
| X5 | :117 | 删 `paper` | real_orders_need_both…[paper-False-False] |

过程记录：M18 首轮存活（测试在第一条告警后下一拍就平完），加“告警后再 5 拍仍在 closing、全程恰 1 条 alert”杀掉。首轮变异脚本没禁字节码：同长度变异（如 N12 `-`→`+`）在同一秒内还原，`.pyc` 的 mtime+size 校验不变，后续运行加载了变异后的字节码，使基线红、部分“被杀”无效；清 `__pycache__` 并以 `PYTHONDONTWRITEBYTECODE=1` 全部重跑，上表为重跑结果。

评审（code-review，两轴）已处理：arcus 4xx 归类、查询异常、结算窗口起点、arcus 均价标注、round `usd`、halt 记账移入 `Trader`、coid 跨账本唯一、`Leg.meta` / `_unhedged` 去重、模块文档不再写死腿名。ADR 0001 的“只读边界”只约束 xviz 服务进程，xlive 的决策记在 map Decisions，未另写 ADR。

留给后续：
- 05：启动对账/恢复、手续费与成交对账（含 arcus 真实均价替换 `avg_est`）、保证金检查。
- 06：Telegram 告警（现只写账本 `alert` / `halt`）。
- 补平按决策价 +30bp 而非当前盘口（代码内 `shortcut:`）。
- 第二腿 / 补平 / closing 剩余量不再检查场所最小量：lighter 部分成交 < $5 时 arcus 会拒 → 走补平停机；补平或 closing 剩余 < lighter 0.1 时可能一直被拒，只有一次 60s 告警，需人工处理。
- 第二腿结算未知时直接停机、不补平第一腿（第二腿可能已成交，补平会把敞口翻到另一边）。
- 同机 arcus ws 限额：实盘程序多开 ArcusVenue 的 ws（与 xcollect 共享按 IP 限额），被拒订阅只会让该腿无盘口/无回报，首次实盘前需在 05/07 确认订阅成功。
