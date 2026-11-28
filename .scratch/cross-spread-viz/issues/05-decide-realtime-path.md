# 决定近实时监控的数据通路

Type: grilling
Label: wayfinder:grilling
Status: resolved
Assignee: agent
Parent: [规划跨所价差回归的可视化界面](../map.md)
Blocked by: 03

## Question

近实时监控如何拿到最新盘口：界面轮询当日正在追加的 CSV，还是让 xcollect 额外推送（本机 socket 等）？需定刷新频率、对 xcollect 的改动边界（只读原则下仍不得控制服务）、中枢在实时场景下怎么滚动计算。

## Answer

2026-11-28 与用户经两轮 grilling 定下。实测耗时与内存占用见 [`../assets/05-realtime-cost.md`](../assets/05-realtime-cost.md)。按 domain-modeling 标准不另立 ADR：本决定是 [ADR 0001](../../../docs/adr/0001-cross-spread-viz-architecture.md) 只读边界与单一规则源的自然延续，输入层后续如要替换也局限于单个读取模块，完整规格将汇入 `docs/strategies/cross-spread-viz-spec.md`。

- **数据通路与 `xcollect` 改动边界**：完全不改动 `tools/xcollect.py`；由 `xviz` 服务端纯只读按 `(inode, 字节偏移量)` 增量追踪（tail）当日正在追加的 `.csv`，不新增本机 socket 推送。若按 10 s 推送只省不到 1 秒却引入 IPC 故障面；若推亚秒级则与 `sim.py` 的 10 s 回测口径脱节。
- **刷新频率与延迟**：跟随 `xcollect` 的 10 秒采样节拍（每 10 秒产出一个新点，落盘后约 1–2 秒内推送到前端），不追求亚秒级刷新，与 ADR 0001 前端每 10 s 调一次 `setData` 一致。
- **轮询时机、半拍竞态与残行处理**：后端单一后台协程按 10 s 墙钟网格对齐，在每个整点后 `+1 s`（`:01, :11, ...`）增量扫盘一次；若部分活跃市场尚未落盘该拍，则在 `+3 s` 补扫一次。文件末尾未以 `\n` 结尾的残行跳过不解析、不推进偏移量，等下次扫盘补齐。
- **推送协议与心跳**：后端到前端统一用 **SSE**（`aiohttp.web.StreamResponse`，原生 `EventSource` 支持 SSH 隧道闪断自动重连、`curl -N` 可直接调试）；仅在有新 tick 产出时推送事件，并每 30 s 发送一次 SSE 注释心跳（`: keepalive\n\n`）防止隧道空闲断开；切换回归配对、改参数、启停重跑走普通 HTTP（留意 HTTP/1.1 同源约 6 个并发连接上限）。
- **实时中枢滚动计算**：将 `entropy_arb/cross/sim.py` 中 `spreads()` 的滑动窗口中位数逻辑（`deque` + 有序列表，严格不含当前时刻，有效点不足 `min_fill` 时无效）抽成一个可增量追加单拍的状态对象，让 `sim.spreads` 直接调用，实现实时与回测共用同一份计算逻辑；服务启动或跨 UTC 零点时按工单 04 约定从前一天缓存预热前 `window` 秒报价。
- **实时总览口径（无虚拟持仓）**：近实时监控总览只计算并展示每个回归配对当前的瞬时量（最新中间价价差、中枢、偏离、吃盘口成本、扣费后净偏离及是否达到入场阈值、两腿盘口 `age_ms` 与深度是否达标），不在实时状态机里维护路径依赖的虚拟持仓与止损冷却（`stopped`）；进出场标记与止损冷却在单配对详情图按选定时间范围跑 `sim.simulate`。
- **内存热区（承接工单 04 当日增量读取）**：进程内常驻保留「今日全天 + 昨日末尾 `window` 秒预热」的默认参数报价（145–207 个市场满天外推约 309–441 MB）；实时监控直接增量更新，单配对详情页看今天（未改 `notional` / `max_age_ms`）直接复用内存热区、免重读明文 CSV；跨 UTC 零点、昨日压成 `.csv.gz` 后自动释放昨日全天内存，只留预热所需的最后 `window` 秒，保证内存有上界。
- **非默认参数（调参）**：全局实时总览固定只维护一套默认参数（`sim.Params()` + `record/fees.yaml`）；用户在单配对详情页改参数看实时图时，仅对该回归配对按需重算——未改 `notional` / `max_age_ms` 直接复用默认报价，改了则按需重读该配对两条腿的当日 CSV，不扩充全局内存热区。
- **UTC 零点切日、`rediscover` 与断流判定**：检测到 UTC 日期变化或新日 `markets.json` 出现时，先对昨日 `.csv` 尾部补扫（若已被 `compress_past` 删除则安静忽略，必要时改读 `.csv.gz` 补尾拍），随后切到新日并将偏移量归零，各回归配对的滚动中枢窗口保持连续不断档；每次扫盘检查当日 `markets.json` 的 mtime 以跟进盘中 `rediscover`；单市场沿用 `max_age_ms=5000` 判定陈旧/缺深（`age_ms < 0`、超时或深度不足 `notional` 时该拍不入中枢窗口），全市场连续超过 30 s（3 个周期）无任何新 tick 落盘时经 SSE 推送全局「采集停滞」状态提示（严格遵守只读边界，不控制 `entropy-xcollect.service`）。
- **启动冷加载**：`xviz` 先绑定 `127.0.0.1:8765` 立即对外响应，在后台线程（`asyncio.to_thread`）完成昨日预热与今日已有 CSV 冷加载（预计 1–10 s）；加载期间历史回测页与接口正常可用，近实时接口与 SSE 返回明确的 `warming_up` 状态，就绪后立即推送首帧快照并切入 10 s 增量推送。
- **开发地图待办**：在 `sim.py` 抽取增量状态机并编写与原 `sim.spreads` 逐比特等价的单元测试；补充残行、半拍补扫、UTC 零点 `compress_past` 删文件容错、`markets.json` 热更新、采集停滞判定以及 `warming_up` / SSE 心跳测试。

