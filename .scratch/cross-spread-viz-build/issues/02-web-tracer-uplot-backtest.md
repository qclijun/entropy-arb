# 02: 贯穿路径：Web 服务壳、变体 B 终端与 uPlot 三联图回测浏览

**What to build:** 参照规格 `docs/strategies/cross-spread-viz-spec.md` §3、§6、§7、§9、§10 与 ADR 0001，打通第一条浏览器端到端可演示的垂直路径：将 uPlot 1.6.32 js/css 入库本地托管（不走外部 CDN），启动 `aiohttp.web` 只读本机服务（默认监听 `127.0.0.1:8765`）与命令行启动入口；实现变体 B 三栏量化终端外壳（最左极窄 4 模式导轨，其余模式先置占位；`研究台` 常驻左侧回归配对列表，支持关键词搜索与 `↑`/`↓` 键零跳转原地切换右侧视图）；读取全量回测 JSON 固定按主入场档位排行（禁止多档取 `max` 排序），附回合 `< 10` 或有效时长 `< 48 h` 的「小样本」标记与「默认隐藏小样本」勾选开关；选中回归配对经 `asyncio.to_thread` 现算并渲染 `uPlot.sync` 联动三联图（Pane 1 绝对价差 + 中枢 + 可开关可成交双轨；Pane 2 偏离归零 `mid - 中枢` + 对称入场阈值带 + 按方向 `▼`/`▲` 与出场原因 `revert ●` / `stop ✕` / `time ■` / `open ○` 区分的进出场标记及回合连线；Pane 3 单回合净盈亏柱 + 累计已实现盈亏折线；相邻点间隔 `>180 s` 断线不硬连），下方 `回合明细` 点行聚焦 `[t_in - 1800, t_out + 1800]` 并高亮该回合；所有收益与 KPI 常驻「样本内（In-Sample）」与「不含资金费」（均持仓 `≥ 60 分钟` 或含 `time` 回合显示琥珀色强提示）并展示 `ex-best`；前端不计算任何派生数；Web 服务包纳入 `scripts/check.sh` 的 `mypy` 范围。

**Blocked by:** 01 (共享回测核心、报价层缓存与中枢预热)

**Status:** done

- [x] 单条启动命令拉起 `127.0.0.1:8765` 服务，静态页无任何外部 CDN 请求，变体 B 终端可正常浏览真实回测排行
- [x] 排行表固定按主入场档位排序，正确标记小样本（`<10` 回合或 `<48h`）并支持默认隐藏与取消查看全量
- [x] 点击列表或按 `↑`/`↓` 原地刷新三联图，`uPlot.sync` 拖动缩放、双击还原、同步竖直十字线与顶部读数栏联动正常，点回合行聚焦对应区间
- [x] 三联图全部曲线、对称阈值带、进出场标记、累计 PnL 与 `ex-best` 均由 Python 计算下发，前端零派生计算；常驻「样本内」「不含资金费」与长持仓/`time` 出场强提示
- [x] Web 服务模块纳入 `scripts/check.sh` 的 `mypy` 范围且全部单测与类型检查通过

## 实现记录（2026-11-28）

- 服务：`entropy_arb/xviz/server.py`（`aiohttp.web`，只绑 `127.0.0.1`，CLI 只开放 `--port`/`--runs`），入口 `tools/xviz.py`；视图模型 `entropy_arb/xviz/views.py`（排行、小样本/资金费标记、`ex-best`、三联图序列、`>180 s` 断档插空行、回合聚焦区间全部在 Python 算）。
- 接口：`GET /`、`/static/*`、`/api/runs`、`/api/runs/{id}`（读 `logs/xviz/runs/<id>/result.json`，按 `primary_entry_key` 排序）、`/api/pair?run=&pair=`（`asyncio.to_thread` 用该 run 的天数/参数/往返费复跑 `backtest_pair`，gzip 下发）。
- 前端：`static/index.html`、`app.js`、`app.css` + 入库 `vendor/uPlot` 1.6.32；进出场标记、回合连线、盈亏柱用 uPlot `draw` hook 按 Python 下发的坐标画；三图 x 轴缩放靠 `setScale` hook 互相同步，十字线靠 `uPlot.sync`。
- 共用：`entropy_arb/cross/quotes.cache_dir_for()` 取代 `xbacktest` 里的内联缓存目录推导，CLI 与服务一致。
- 验证：`scripts/check.sh` 全绿（mypy 范围加入 `entropy_arb/xviz`、`tools/xviz.py`）；真实全历史 run（539 对，429 小样本）单对详情 ~0.35 s、gzip ~650 KB；headless Chrome + CDP 验过 ↑/↓ 切换、回合行聚焦、拖动缩放同步、双击还原、小样本开关、零外部请求。
- 未做（留给后续票）：左栏「近实时」页签、参数条预设/冻结/重跑按钮、底部「实时两腿盘口」「重跑进度」页签。
