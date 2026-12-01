# 03: 纸面模式贯穿路径

**What to build:** `tools/xlive.py --paper --config live/config-xlive-ant.yaml` 端到端跑通：订阅两场所盘口（复用 maker 适配器的 `book()`，不需凭据也能跑）→ 1s 固定节拍取盘口、`sim.quote` 按 notional 深度成交价 → `RollingCenter`（启动从 `logs/xbooks-1s/` 读最近 2h 预热，覆盖不足不交易）→ 01 状态机 → 纸面成交（下一拍盘口按深度成交）→ 写账本（`maker/ledger.py`，`kind="round"` 等事件，标 `paper`）到 `logs/xlive/`。配置文件含配对、场所、参数、notional、mode。

**Blocked by:** 01, 08

**Status:** done

- [x] 纸面跑 1h 无异常，账本里有 tick 摘要与 round 事件
- [x] 预热中枢与 `xbacktest --data logs/xbooks-1s` 同时刻中枢一致
- [x] 任一盘口陈旧 > 5s 不开仓
- [x] 提供 `entropy_arb/cross/live.py` 核心与 `tools/xlive.py` 入口；纳入 mypy

## 来自 11 的结论（2026-12-02）

- arcus 盘口新鲜度不能用本地收帧时间，也不能只用帧内 `contents.timestamp`（那是该市场最后变动时间，安静市场会虚高）。用 socket 时钟 = max(最新 `contents.timestamp`, 已回 pong 的 ping 的发送时间)：应用层 `{"type":"ping"}` 的 pong 与盘口帧同序排队（33 市场积压 socket 上两者一起涨到 22s，相关 1.00），pong 回来即证明该 socket 已送达到 ping 发出时刻。实现见 `entropy_arb/cross/venues.py` `ArcusFeed`（`on_raw` / `ping_target` / `_ping_loop`）。
- arcus ws 有**按 IP 共享**的消息限额，超额回 `{"type":"error","message":"Message rate limit exceeded"}`（每条 ping 恰得 pong 或该错误之一）；订阅消息也计入。本机两采集器各 ≤ 2 ping/s 时另一 socket 2/s 无拒绝；68/s 大量拒绝。实盘程序与采集器同机，ping / 订阅都要算进这个预算，且必须处理该错误帧（被拒的订阅 = 没有盘口）。
- 局限：pong 只证明网关→本机已送达，撮合→网关上游积压看不见；pong 用本地钟、盘口用 arcus 钟，本地钟偏快则 age 偏小；限额错误不带 id，被拒的订阅不会自动重试，实盘需自己确认订阅成功（收到 `subscribed` 快照）再交易。

## 进展（2026-12-02）

- **决定（用户 12-02）**：盘口不用 maker 适配器的 `book()`，改用 1s 采集器同一套 `entropy_arb/cross/venues.py` feed（无凭据；age 按交易所时间 + pong，见 11），纸面与 1s 回测数据同源。04 实盘时 maker 适配器只管下单与成交。
- `entropy_arb/cross/live.py`：`quote_of`（与回放同一 `max_age_ms` 过滤，arcus 字符串价位转 float）+ `Pair`（`warm` 只喂中枢；`step` = `sim.simulate` 逐拍展开：在前 `lag` 个有效拍决策、超过 `(lag+2)*interval` 的决策作废、按本拍深度价成交）。`sim._close_pnl` 改名 `close_pnl` 供其复用。
- `tools/xlive.py --paper --config live/config-xlive-ant.yaml`（配置含 `mode: paper`，非纸面直接退出）：A/B 按 market id 排序、`fee_rt = 2×(fee_a+fee_b)` 含 `record/fees.yaml` 折扣，与 xbacktest 一致（ANT 2.128bp）；从 `logs/xbooks-1s` 预热最近 `window`，首个实盘拍再补读预热之后的采集拍（否则缺几拍，12-02 冒烟实测差 0.0015bp 即此）；整秒网格采样；墙钟回退的拍跳过；账本 `logs/xlive/ANT.sqlite`：`start`、`warm`（首拍中枢）、`open`、`round`、每分钟 `tick`（拍数、有效拍、两腿最大 age、仓位、mid、center）、`stop`，均标 `paper`，open/round 附 `Rule.state()`。单实例 flock。
- 验收：
  - 预热中枢：12-02 01:57 运行首拍 t=1796147862 中枢 4.0011779282150295bp，与 `sim.spreads` 在 `logs/xbooks-1s` 同一秒的中枢**完全相同**。
  - 陈旧不开仓：age > `max_age_ms`（1000ms，严于 5s）的盘口不成拍，不决策不成交；测试覆盖 5s 陈旧腿挡掉本该发生的开仓。
  - mypy：`live.py`、`xlive.py` 纳入 `scripts/check.sh`；新增 `mypy.ini` 只忽略 `entropy_arb.cross.venues` 自身的既有错误（它不在类型范围内，被 xlive 导入才被检查）。`scripts/check.sh` 631 passed、mypy 46 files 通过。
  - 纸面 1h（12-02 01:57–02:58，最终代码，`logs/xlive/paper-20261202b.log`，账本 `logs/xlive/ANT.sqlite`）：无错误/告警；61 条 `tick` 摘要 + `start`/`warm`/`stop`；有效拍 3521/3620（97.3%，其余为 arcus age > 1s），arcus 最大 age 2190ms、lighter 1021ms。entry 15bp 下 0 笔——同窗口 1s 回放（`logs/xbooks-1s`）也是 0 笔（偏离中枢 −12.9..17.2bp，过不了 15bp + 穿价 ~2.6bp + 费 2.13bp），即未漏单。
  - round 事件（验收补充，entry 2bp 仅作测试，`live/config-xlive-ant-entry2.yaml`，账本 `logs/xlive/ANT-entry2-test.sqlite`，30 分钟）：纸面 11 笔 open + 11 笔 round（均 revert、均标 paper），合计 −$1.87；同窗口 1s 回放 10 笔、−$2.00；8 笔开仓秒与方向完全相同，9/11 在 ±2s 内有同向回放单。差异来自开跑后本进程自己采样、与采集器不是同一份盘口。
- 变异证明（逐条改坏后还原）：
  - `live.py`：M1 去掉 `max_age_ms` 过滤、M10 `<=`→`<`、M7 不转 float → `test_a_quote_counts_only_while_the_venue_confirmed_it_recently`；M2 不判最大间隔、M11 间隔 `<=`→`<` → `test_a_decision_expires_when_the_next_book_is_too_far_away`；M3 成交方向反、M5 warm 不进中枢、M6 不扣费、M9 开仓记在决策拍、M12 usd 不乘 notional → `test_live_pair_trades_exactly_like_the_replay`；M4 不记有效拍 → 同上及 `test_a_stale_leg_blocks_the_open_it_would_have_made`；M8 单腿也成拍 → `test_a_stale_leg_blocks_the_open_it_would_have_made`。
  - `xlive.py warm`：W1 起点含端点、W2 终点含端点、W3 不滤陈旧/空报价、W4 无拍时返回 None → `test_warmup_reads_only_the_collectors_fresh_ticks_strictly_inside_the_range`。
  - 未覆盖（主循环 I/O，未单测）：墙钟回退跳拍、首拍补读、flock、`--paper`/`mode` 门。
- 已知局限：重启不恢复持仓（`Rule.restore` 与账本对账归 05）；实盘后中枢由本进程自己的采样推进，与采集器的采样不是同一份；本进程的 arcus ping（≤2/s）计入按 IP 限额，与两采集器合计 ≤6/s（11 已测此量级无拒绝）；live 未按采集器 `depth_usd` 截断盘口（$500 名义下无影响）。
