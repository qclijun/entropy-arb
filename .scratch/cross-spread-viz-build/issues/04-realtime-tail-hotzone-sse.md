# 04: 近实时增量 Tail 通路、今日内存热区与 SSE 10s 监控

**What to build:** 参照规格 `docs/strategies/cross-spread-viz-spec.md` §5、§6、§9、§10，在不改动 `tools/xcollect.py` 的前提下打通近实时监控：服务启动先绑定端口立即对外响应，后台线程完成昨日末尾 `window` 秒预热与今日已有 CSV 冷加载（加载期间历史回测可用，实时接口与 SSE 返回明确的 `warming_up` 状态）；单一 10 s 墙钟对齐协程按 `(inode, 字节偏移量)` 在整点 `+1 s` 增量扫盘、`+3 s` 补扫未落盘市场、跳过末尾未以换行结尾的残行且不推进偏移量；在进程内常驻维护「今日全天 + 昨日预热窗口」默认参数报价热区，调用共享增量中枢状态机推进每个回归配对的瞬时价差、中枢、偏离、吃盘口成本、扣费净偏离与两腿状态（不维护虚拟持仓或 `stopped` 冷却），同时供单配对查看含今日的详情时直接复用、免去重读明文 CSV（改了 `notional` 或 `max_age_ms` 时才按需重读该配对两腿当日 CSV）；处理 UTC 零点切日（尾部补扫容错 `compress_past` 删文件、必要时读 `.csv.gz` 补尾拍、释放昨日全天内存保持中枢连续）、每次扫盘检查当日 `markets.json` mtime 跟进盘中 `rediscover`、单市场 `max_age_ms=5000` 失效与全市场连续 `>30 s` 无新拍「采集停滞」告警；经 SSE 推送新拍与每 30 s `: keepalive` 心跳，驱动 `研究台` 左侧「近实时」列表、底部「实时两腿盘口」与图表每 10 s `setData` 更新。

**Blocked by:** 02 (贯穿路径：Web 服务壳、变体 B 终端与 uPlot 三联图回测浏览)

**Status:** done

- [x] `tools/xcollect.py` 保持零改动；单测覆盖末尾残行跳过不推进偏移量、`+3 s` 补扫、UTC 切日 `compress_past` 删文件容错与中枢连续性、`markets.json` 热更新及全市场 `>30 s` 采集停滞判定
- [x] 冷启动先绑定端口立即可响应，加载期间历史回测正常服务、实时接口与 SSE 返回 `warming_up`，就绪后立即推首帧快照并每 30 s 发 `: keepalive` 心跳
- [x] 默认参数查看含今日的单配对详情直接命中今日内存热区；改了 `notional` / `max_age_ms` 时按需重读该配对两腿当日 CSV 且不污染全局热区
- [x] `研究台` 左侧「近实时」列表仅展示瞬时偏离/净偏离与两腿状态（无虚拟持仓），底部展示实时两腿盘口，图表随 10 s 新拍更新且采集停滞时出现全局红条提示
- [x] 全部单测与 `scripts/check.sh` 通过

## 实现记录（2026-11-28）

- `entropy_arb/xviz/live.py`：`Tail`（`(inode, offset)`，末尾无 `\n` 的残行不解析不推进；inode 变化从 0 重读）；`Live` 热区（今日全天 + 昨日末 `window` 秒，`sim.Params()` 默认参数，冷启动昨日走 Parquet 缓存）；每对一个 `sim.RollingCenter`，只推进到两腿都已写过的最旧拍（`min(seen_a, seen_b)`），所以 `+1 s` 只到一条腿、`+3 s` 才到另一条腿时中枢仍与 `sim.spreads` 逐比特一致；切日先补读昨日尾部（`.csv` 已被 `compress_past` 删就读 `.csv.gz`），再裁掉 `window` 之前的昨日数据；每次扫盘看 `markets.json` mtime，新市场从偏移 0 读；`stalled` = 最新拍距今 `> 30 s`。总览只给瞬时 mid/中枢/偏离/吃单成本/扣费净偏离/是否达 15bp 入场线与两腿状态（ok/stale/shallow/empty），无虚拟持仓。
- 服务：`cleanup_ctx` 起后台协程，端口先绑定（实测 0.13 s 可响应，3.4 s 热区就绪）；`GET /api/live` 与 SSE 首帧在就绪前为 `{"status": "warming_up"}`，就绪即推首帧，之后有新拍才推 `live`，停滞状态变化也推；`/api/pair` 在 Run 天数含今日且 `notional`/`max_age_ms`/`interval` 与热区一致时今日报价直接取热区，否则 `load_quotes` 重读该对两腿当日 CSV，热区不变。`tools/xcollect.py` 零改动。
- 前端：左栏「回测排行 | 近实时」，近实时列表按扣费净偏离排序并带两腿状态点；底部「实时两腿盘口」；全局红条「采集停滞」；选中配对的 Run 含今日时每个 `live` 事件重取 `/api/pair` 并 `setData`（缩放中则保持缩放）。`shortcut:` 每拍整对重取（~0.3 s、gzip ~650 KB），以后需要再改增量下发。
- 验证：`tests/test_xviz_live.py` 覆盖残行、补扫、切日 + `compress_past` + 中枢逐比特连续（变异测试：去掉 `.gz` 补尾即失败）、`markets.json` 热更新、停滞阈值、`warming_up` → 首帧与 keepalive、热区复用与改 `notional` 重读不污染热区；`scripts/check.sh` 600 passed；真实采集数据上 headless Chrome 验过近实时列表、两腿盘口与 10 s 刷新。
