# 对冲成本 阶段 2 评估与工程实现报告（2026-12-05）

> **状态**：阶段 2 研究、离线量化评估、代码实现、单元测试与 17/17 变异验证已完成（只读历史与实盘日志，未修改 `live/config-maker.yaml`，未重启或修改任何运行中 systemd 服务）。所有新参数默认关闭（`false` / `""` / `0.0`），保持现有实盘与回放行为完全兼容；进入阶段 3 离线回放与实盘 A/B 需经批准后开启。

## 1. 数据来源与时钟审计

所有分析脚本见 [phase2.py](file:///home/jerel/workspace/GitHub/entropy-arb/.scratch/ondo-lp-maker-build/assets/phase2/phase2.py)（`uv run --no-project --with numpy python3` 执行，随机种子 `7`，独立同分布指标使用 `2000` 次自助法，时间序列挂单回放使用 `500` 次 5 分钟块自助法），完整原始输出见 [phase2-output-2026-12-05.md](file:///home/jerel/workspace/GitHub/entropy-arb/.scratch/ondo-lp-maker-build/assets/phase2/phase2-output-2026-12-05.md)。

| 数据源 | 样本规模与时间跨度 | 用途与说明 |
| --- | --- | --- |
| `live/logs/maker-live.db`（只读 `mode=ro`） | Ondo 成交 `73` 笔（跨度 `6.94 h`，名义额 `$2,520.20`），其中带 `hedge_mid` 的 `fill_push` `63` 笔 | 提速前（`n=60` 延迟 / `n=56` 成本）与提速后（`n=7`）对比、长周期 markout、条件反事实 |
| `logs/xbooks-1s/2026-12-05/lighter.SNDK.csv` | `19,639` 条 1 s 盘口（`5.46 h`） | 波动率、半价差、600 s 长周期漂移、被动挂单与 Whalley–Wilmott 区间反事实 |
| `logs/minutes-lighter-SNDK.csv` | 干净分钟样本 `20,971` 条（其中 Sat/Sun UTC `6,044` 条） | 多周周末实现波动率稳健性检验（过滤 `>1000 bps` 拆股跳变） |
| `logs/ticks/2026-12-05/lighter.SNDK.csv` | `50,245` 条最优价变化（`srv_ms` 跨度 `195.5 min`） | 亚秒漂移、Hayashi–Yoshida、VECM 信息份额、全深度报价回放 |
| `logs/ticks/2026-12-05/ondo.SNDK.csv` | `5,161` 条最优价变化（`srv_ms` 跨度 `118.8 min`） | 同上（注意 `tickrec` 走 DIRECT `7898`，本机收到时间对 Ondo 偏慢） |
| `logs/ticks/2026-12-05/{lighter,ondo}.raw.tsv.gz` | Ondo 深度快照 `27,040` 帧（`119.1 min`）、Ondo 公开成交 `50` 笔、Lighter 逐笔成交 `2,622` 笔 | 用 `zlib.decompressobj(16 + zlib.MAX_WBITS)` 流式读取仍在写入的 gzip 文件，用于毫秒级被动成交与完整深度挂单回放 |
| `logs/ticks/2026-12-05/clock.csv` & `rtt.csv` | chrony `111` 条；RTT 两所 × 两路径各 `111` 组有效探测 | chrony `system_time_s` 均值 `-0.0007 ms`、NTP `last_offset` `-16.79 ms`（rms `9.67 ms`）；RTT 配对检验 |

## 2. 阶段 2 手段汇总：成本项对应、估算收益与取舍结论

阶段 1 基线（护栏前 `n=56`）每 `$10k` Ondo 成交总成本 `-4.73 [-6.06, -3.42]` bps：其中可被执行与报价策略优化的核心部分为 **latency `-2.02 [-2.92, -1.21]` bps**、**execution `-1.15 [-1.88, -0.45]` bps** 与 **edge（成交瞬时相对公允价）`+0.21 [-0.37, +0.80]` bps**；Ondo 手续费 `-1.40` bps 与结构性基差 `-0.37` bps 不随执行路径改变。

| 手段 | 对应成本项 | 估算收益（bps / $/10k）与置信区间 | 对 0–5 bps 挂单奖励得分影响 | 结论与实现状态 |
| --- | --- | --- | --- | --- |
| **1a. 已上线提速**（`idle_sync_sec=10`, `book_ws_fills=true`, `warm_signer`） | `latency` + `execution` | 端到端延迟 `3.063s → 1.536s [1.329, 2.041]`；`latency+execution` `-3.17 → -1.40` bps（`n=7` 过渡样本仍含 6 笔冷 TLS） | 无负面影响 | **已合入实盘**（`6a0404d`、`87b88eb`、`6badbe5`） |
| **1b. 成交推送直接对冲 + 紧急唤醒**（`hedge.direct_push_hedge` + `urgent`） | `latency` + `edge`（护栏反应） | 消去 `推送→意图` `358 ms [190, 710]`（含跳过 `MIN_STEP_SEC` `~100 ms`、Ondo REST `_pull_fills` 与 `lifecycle.apply`）；总延迟再降至 `~0.42–0.50 s`，预计再省 **`~0.3–0.6 bps`**（`$0.3–$0.6 / $10k`，待阶段 3/实盘验证） | `FastGuard` 下 `R(k=0)` `100.3% [100.1, 100.5]%`、`R(1)` `98.7%`，护栏暴露 `<1bp` 减半（`0.67% → 0.38%`） | **已实现（开关默认 `false`）** |
| **1c. 仅 Lighter 接口绕开代理**（`hedge.proxy: "http://127.0.0.1:7898"`） | `latency` + `execution` | Lighter reused RTT 降 **`-57.0 [-59.5, -54.4] ms`**（`117.6 → 60.8 ms`），fresh 降 `-603.0 ms`；Ondo 走 DIRECT 反而慢 `+163.8 [+157.2, +175.0] ms`，故保留 Ondo 走 TUN | 无直接影响；FastGuard 下可缩短 Lighter WS 单程 `~28 ms` | **已实现（仅 Lighter，默认 `""`）** |
| **2a. Lighter 被动挂单对冲**（`post-only` + 超时 τ 回退 IOC） | `execution`（省半价差 ~1.0 bps） | 实盘毒流（`n=60`）：相对 IOC **亏 `-0.26 [-0.89, +0.35]` 至 `-0.75 [-1.59, +0.05]` bps**；全市场毫秒成交（`n=50`）：`τ=2s` 仅 `+0.20 [-0.26, +0.67]` bps（95% CI 跨 0），且消耗 3× 限频（`60 req/min` 预算下高危） | 间接增加未对冲暴露与 429 风险 | **否决（不实现）**，保留即时 IOC |
| **2b. Whalley–Wilmott 区间对冲**（`hedge.band_usd`） | `execution`（净额抵消省半价差）vs 持有漂移风险 | 无漂移解析解 `B*` 在 `$20/$200` 为 `$64–$137`，在 `$2k/$4k` 为 `$3.7k–$8.0k`；但实盘成交带永久逆向选择（`+1s -3.48`, `+300s -5.96 bps` 不回归），`n=60` 反事实引入 `±2.3 至 ±10.5 bps` 随机游走方差，大概率不满足 $\alpha_{\text{rem}} < p_{\text{net}}\varepsilon$ | 不改变挂单得分，但超 `unhedged_alarm_usd` 会触发 L2 停挂 | **仅作为可配置参数实现（默认 `0.0`，收盘/L2 强制清零）**，待阶段 3 多周末数据验证 |
| **3. 约束内公允价中心挂单 + 护栏阈值**（`quote.fair_center`, `fair_source`） | `edge`（防过时挂单）+ 奖励最大化 | 119.1 min 全深度回放：`FV-mid d=3.0 [2,4.5] gc=1/2` 提升 `Q%` `90.8% → 95.6%`，**`R(k=0)` 升至 `104.8% [102.8, 107.3]%`、`R(k=1)` `121.9% [112.8, 134.0]%`**，且 `<=0bp` 暴露减半（`0.06% → 0.03%`）；`gc=1.5/2.5` 保持 `R(k=0)=99.5% [97.6, 101.5]%`、`R(1)=116.8%` 且 `<1bp` 暴露再降 5 倍（`0.67% → 0.14%`） | **显著提升或持平 0–5 bps 奖励得分**（对比：无公允价中心下收紧 `gc=1.5/2.5` 会使 `R(0)` 跌至 `91.9%`） | **已实现（开关默认 `false` / `"mid"`）** |

## 3. 详细量化分析

### 3.1 手段一：延迟（`phase2-output-2026-12-05.md` §1）

1. **提速前 vs 提速后延迟链拆解**：
   - 提速前（`n=60`）：Ondo 撮合 → Lighter 成交总耗时 **`3.063 [2.906, 3.140] s`**，主要瓶颈为 `推送 → 对冲意图` **`1.243 [1.152, 1.361] s`** 与 `意图 → Lighter 成交` **`1.761 [1.729, 1.776] s`**。
   - 提速后过渡样本（`n=7`，已含 `idle_sync_sec=10`、`book_ws_fills=true`、`t_send/t_tx_ack` 打点）：总耗时已腰斩至 **`1.536 [1.329, 2.041] s`**（p90 `2.229 s`），其中 `推送 → 意图` 降至 **`0.358 [0.190, 0.710] s`**，`意图 → 成交` 降至 **`1.118 [1.063, 1.535] s`**（拆分：`b2 意图→开始签名` `0.007 s`、`c1 签名+sendTx RTT` `0.855 s`、`c2 sendTx回执→Lighter成交` `0.267 s`）。注意前 6 笔发生在 `warm_signer`（`6badbe5`）上线前，受 aiohttp 15 s 空闲断连后的冷 TLS 握手拖累（`0.77–1.30 s`）；保活上线后的 `hedge-3357` 中 `c1` 仅为 `0.275 s`。
   - 尚未消除的延迟（本阶段代码已实现、默认关闭）：
     - `推送 → 意图` 的 `0.358 s` 来自于必须等待上一轮 `Core.step()` 中的 Ondo REST `_pull_fills`、`lifecycle.apply` 与 `runner` 中的 `MIN_STEP_SEC = 0.2 s` 休眠。开启 `hedge.direct_push_hedge: true` 后，`_on_push` 在异步队列空闲Yield点（或进入 `step()` 最前端）直接抢锁发 Lighter IOC，绕开 Ondo REST 与节流休眠（预计 `推送 → t_send` 压缩到 `<15 ms`）。
     - `urgent` 唤醒队列在收到两所成交推送或护栏/触顶破位时立即中断 `MIN_STEP_SEC` 等待，消去平均 `~100 ms` 主循环等待。
2. **代理绕行对比（`rtt.csv`，`n=111`）**：
   - Lighter：`direct7898` 复用连接 p50 **`60.8 [59.5, 61.9] ms`**（p90 `136.1 ms`）vs `tun` **`117.6 [115.5, 118.4] ms`**（p90 `147.4 ms`），配对差 **`-57.0 [-59.5, -54.4] ms`**（均值 `-61.4 ms`）；新连接 p50 更是由 `811.4 ms` 降至 `209.1 ms`（差 `-603.0 ms`）。
   - Ondo：`direct7898` 复用 p50 **`298.0 [291.7, 328.8] ms`**（p90 `1005.0 ms`）显著劣于 `tun` **`133.0 [131.3, 134.7] ms`**（配对差 **`+163.8 [+157.2, +175.0] ms`**，均值 `+365.4 ms`）。
   - **架构决策**：绝不能整进程设 `HTTPS_PROXY=direct`，必须仅在 Lighter 适配器层（`LighterVenue` + `SignerClient.api_client.rest_client` + `LighterBookFeed` + `AccountOrdersFeed`）注入 `hedge.proxy`，Ondo 维持 `tun`。
3. **118.8 分钟全窗口领先滞后与亚秒漂移**：
   - 更新阶段 1 的 12 分钟初测：在 `118.8 min` 毫秒数据（Ondo mid 变动 `3,131` 次，Lighter `8,782` 次）上，交易所时间戳 Hayashi–Yoshida 相关峰值在 **`+0.05 s`**（`corr=0.912`，95% CI `[+0.00, +0.20] s`，同期 0 s 相关 `0.910`）；本机收到时间戳因录制走 `7898` 拖慢 Ondo，峰值为 `+0.40 s`（`0.814`）。VECM 信息份额（`100 ms` 网格、`10` 阶滞后、`71,304` 点）显示 Lighter 贡献 **`0.980–0.983`**（中点 95% CI `[0.675, 0.865]`，组分份额 `0.851`），确认价格发现高度集中在 Lighter。
   - 亚秒级漂移曲线：实盘毫秒覆盖成交（`n=7`）在 `+0.1 s` 已走 `-0.77 [-1.26, -0.28]` bps、`+0.2 s` 达 `-1.47 [-2.95, -0.42]` bps；全市场公开成交（`n=50`）在 `+0.2 s` 达 `-0.28 [-0.55, -0.08]` bps、`+0.5 s` 达 `-0.33 [-0.66, -0.05]` bps。把 `Ondo 撮合 → Lighter 成交` 从 `3.06 s`（或过渡期 `1.54 s`）压到 `~0.45 s` 的可实现上限（Standard 档固有 `300 ms` taker 延迟），主要省下 `0.5 s → 1.5/3.0 s` 之间的 `~0.3–1.0 bps` 延迟漂移；而 `0 → 300 ms` 段属于 Standard 档零手续费模式的物理下限（升级 Premium 需付 `2.8–3.5 bps` taker 费，远高于节省额）。

### 3.2 手段二：对冲方式三方对比（`phase2-output-2026-12-05.md` §2）

1. **波动率、价差与长周期回归检验**：
   - 周末 SNDK 实现波动率：今日 1 s 盘口 `σ(60s) = 1.170 bps/√s`（`9.06 bps/√min`，年化 `65.7%`；`1s`/`10s`/`300s` 分别为 `1.174`/`1.186`/`1.123`，多尺度稳定）；历史多周 Sat/Sun UTC 分钟线（`n=6,044`）`σ = 1.116 bps/√s`，高度一致。Lighter 半价差 `ε` 均值 `0.97 bps`、p50 `0.98 bps`。
   - 长周期 markout（`n=60`）：成交后 `+1 s: -3.48 [-4.19, -2.80]`、`+5 s: -4.39 [-5.55, -3.29]`、`+30 s: -3.89 [-6.31, -1.44]`、`+300 s: -5.96 [-12.40, -0.05]`、`+600 s: -5.34 [-14.63, +4.24]` bps。**在 10 分钟尺度上无任何均值回归**，属于永久性信息冲击（adverse selection）。
2. **Lighter 被动挂单对冲 vs 即时 IOC**：
   - 在实盘 60 笔成交（1 s 盘口）上，即时 IOC 均损益 `-4.60 [-5.35, -3.89]` bps；若先在 Lighter 最优档挂 `post-only` 等待 `τ ∈ {1, 2, 3, 5, 10, 30} s` 再回退 IOC，被动成交仅赚 `+0.82~+0.99 bps`（半价差），但未成交那批在等待期间继续承受 `-5.35` 至 `-10.57 bps` 的单边漂移，整体全样本相对 IOC **净亏 `-0.26 [-0.89, +0.35]` 至 `-0.75 [-1.59, +0.05]` bps**。
   - 在全市场 50 笔 Ondo 成交 + `2,622` 笔 Lighter 毫秒逐笔成交上，模拟 `0.30 s` 到场 + 超时回退（`+0.50 s`）对比快速 IOC（`+0.50 s`，`-1.28 [-1.60, -1.01]` bps）：严格穿过成交在 `τ=2 s` 仅 `6.0%` 成交、`+0.20 [-0.26, +0.67]` bps，即使零排队乐观模型在 `τ=2 s` 也仅 `+0.43 [+0.00, +0.86]` bps，且在 Standard `60 次/分` 限流下使单次对冲请求翻至 3 倍（挂单+撤单+IOC），遇连环成交极易触发 `429` 阻塞风控。**结论：不采用挂单对冲**。
3. **Whalley–Wilmott 区间对冲**：
   - 按经典无漂移渐近解 $B^* = \left(\frac{3 \varepsilon \sigma_I^2}{2 \gamma \sigma^2}\right)^{1/3}$（其中 $\sigma_I^2 = \lambda Q^2$，实测 $\lambda=10.52\text{ /h}$），在相对风险厌恶 $\text{CRRA} \in \{1,2,5,10\}$ 下：最小单 `$20/$200` 对应 `$64–$137`，机制验证 `$2k/$4k` 对应 `$3,715–$8,003`，目标规模 `$5k/$8k` 对应 `$8,621–$18,573`。
   - **逆向选择修正**：经典 Whalley–Wilmott 假设订单流无信息；当被动成交后仍有残余信息漂移 $\alpha_{\text{rem}} > 0$ 且延迟等待反向流抵消比例为 $p_{\text{net}}$ 时，区间对冲的期望净收益条件为 $\alpha_{\text{rem}} < p_{\text{net}} \cdot \varepsilon$。实盘间隔 `dt<=30s` 同向率 `0.500`、总成交后 `+1s` 至 `+5s` 仍有约 `~1.0–1.5 bps` 永久漂移（$> \varepsilon = 1.00$ bps）。实盘 60 笔反事实中，`B=$20/$40/$60/$100` 的对冲价差从 `-1.14` 降至 `-0.14~-0.31` bps，但持仓漂移与随机游走 1σ 噪声高达 **`±2.21 至 ±10.52 bps`**（对比 `B=$0` 仅 `±0.16 bps`）。
   - **结论**：默认实盘保持 `band_usd: 0.0`（逐笔对冲），但在执行器中实现带强平逃生（`force=True` 于收盘/L2/周一平仓绕过区间）的可配置 `hedge.band_usd`，供阶段 3 在多周末样本上严格检验。

### 3.3 手段三：公允价中心挂单与护栏阈值（`phase2-output-2026-12-05.md` §3）

1. **痛点定量**：在 `63` 笔实盘 `fill_push` 中，成交瞬时相对公允价边际 `edge_vs_fair` 均值为 `+0.28 [-0.26, +0.83]` bps（p50 `+0.01`），其中 **`47.6%` 在成交时已落入公允价不利一侧（`<0 bps`），`73.0%` 距离公允价 `<1.0 bps`**。全天 `119.1 min` 中 `fair - ondo_mid` 的 5%–95% 分位为 **`[-1.97, +1.97]` bps**（std `1.32` bps）：以 Ondo mid 为中心挂 ±3 bps 时，每当 Lighter 偏移超过 ±1 bps，一侧挂单距公允价跌破 2 bps、另一侧却白白离公允价 4–5 bps。
2. **可行区间钳位设计**：`quote.fair_center: true` 在保留全部 Ondo 硬约束（`behind(touch)`、`ahead >= max(ahead_depth_min_usd, impactPriceQuoteSize)`、`dist_ondo_mid <= d_cap_bps`、`safe(guard_place_bps)`）的前提下，计算可行价格区间 `[lo, hi]` 并将理想价 `fair * (1 ± d_target_bps)` 钳位至区间内，同时将静止死区 `[d_min_bps, d_max_bps]` 锚定到 `fair`。当两场所偏离导致一侧贴近护栏时，**向 `d_cap_bps` 外推至安全档位继续拿奖励，而不是直接空挂**；安全侧则推进至更接近公允价的有效档位提高 $e^{-k d}$ 权重。
3. **119.1 分钟全深度回放对照（24 个 5 分钟块 × 500 次块自助法）**：
   - `Base`（Ondo-mid d=3.0, gc=1/2, 293 ms 延迟）：挂单占比 `90.8%`，`R(0)=100%`，`R(1)=100%`，`<=0bp` 暴露 `0.06%`，`<1bp` 暴露 `0.67%`，`734` 次/h。
   - 仅收紧护栏（`Base + gc=1.5/2.5`）：`R(0)` 跌至 **`91.9% [89.7, 93.9]%`**，`R(1)` 跌至 **`85.7% [83.4, 88.1]%`**——明确违反“不降低奖励得分”目标。
   - **`FV-mid d=3.0 [2,4.5] gc=1/2`（含 FastGuard 164 ms）**：`Q%` 升至 **`95.6%`**，**`R(k=0)=104.8% [102.8, 107.3]%`**、**`R(k=1)=121.9% [112.8, 134.0]%`**、`R(k=2)=137.5%`，同时 `<=0bp` 暴露减半（`0.03%`）、`<1bp` 降至 `0.28%`。
   - **`FV-mid d=3.0 [2,4.5] gc=1.5/2.5`**：**`R(k=0)=99.5% [97.6, 101.5]%`**（95% CI 稳含 100%）、**`R(k=1)=116.8% [108.0, 128.6]%`**，并将 `<1bp` 暴露压缩近 5 倍（`0.67% → 0.14%`），是阶段 3 首选对对比组合。
   - **护栏滞回**：重挂率从 `734/h` 适度升至 `~1003–1026/h`（单边每分钟约 `8.4` 次，远低于 `30 req/s` 限流且有 `t_min_rest_sec=5s` + `min_reprice_bps=0.5` 防抖）。`fair_source: "microprice"` 在 `gc=1/2` 下给出相似得分（`R(0)=104.4%`, `R(1)=132.4%`），作为备选在阶段 3 并列回测。

## 4. 代码改动、测试与变异验证

### 4.1 改动清单（全部开关默认关闭，旧配置零变化）

| 文件 | 改动摘要 |
| --- | --- |
| [config.py](file:///home/jerel/workspace/GitHub/entropy-arb/entropy_arb/maker/config.py) | 新增可选且严格类型校验的字段：`quote.fair_center`（`False`）、`quote.fair_source`（`"mid"`/`"microprice"`，默认 `"mid"`）、`hedge.direct_push_hedge`（`False`）、`hedge.proxy`（`""`）、`hedge.band_usd`（`0.0`，按 `capital` 缩放并强制 `< risk.unhedged_alarm_usd`） |
| [strategy.py](file:///home/jerel/workspace/GitHub/entropy-arb/entropy_arb/maker/strategy.py) | 新增 `_feasible_fair_px` 在 `[ahead_min, d_cap_bps, guard_place_bps]` 可行交集内以公允价为中心钳位报价，死区 `[d_min_bps, d_max_bps]` 随 `fair_center` 切换锚点 |
| [hedge.py](file:///home/jerel/workspace/GitHub/entropy-arb/entropy_arb/maker/hedge.py) | `Hedger` 新增 `band_usd`、`_in_flight` 纳入 `has_unknown`、`has_pushed_fills` 与 `force` 逃生参数 |
| [core.py](file:///home/jerel/workspace/GitHub/entropy-arb/entropy_arb/maker/core.py) | 新增 `_book_microprice`、`_hedge_lock` 互斥的 `_run_push_hedge` 异步直接对冲、`step()` 最前端无阻塞优先对冲、`_force_hedge`（L2/收盘/周一平仓绕过区间）、`needs_urgent_step()`、`close_tasks()` |
| [runner.py](file:///home/jerel/workspace/GitHub/entropy-arb/entropy_arb/maker/runner.py) | `run_weekend` 与 `run_process` 支持 `urgent` 事件即时打断 `MIN_STEP_SEC` 等待；传递 `hedge.proxy` 至 `LighterHedgeVenue.from_env`；退出时清理 `core.close_tasks()` |
| [feeds.py](file:///home/jerel/workspace/GitHub/entropy-arb/entropy_arb/feeds.py)、[venue_lighter.py](file:///home/jerel/workspace/GitHub/entropy-arb/entropy_arb/venue_lighter.py)、[maker/venue_lighter.py](file:///home/jerel/workspace/GitHub/entropy-arb/entropy_arb/maker/venue_lighter.py) | 仅对 Lighter REST、签名器（`SignerClient.api_client.configuration.proxy` 与 `rest_client.proxy`）、保活与两路 WS（仅在显式配置 `proxy` 时传入 `ws_connect`，保持默认 `proxy=True` 语义）支持独立代理绕行 |
| 测试文件 | [test_maker_config.py](file:///home/jerel/workspace/GitHub/entropy-arb/tests/test_maker_config.py)、[test_maker_decide.py](file:///home/jerel/workspace/GitHub/entropy-arb/tests/test_maker_decide.py)、[test_maker_hedge.py](file:///home/jerel/workspace/GitHub/entropy-arb/tests/test_maker_hedge.py)、[test_maker_core.py](file:///home/jerel/workspace/GitHub/entropy-arb/tests/test_maker_core.py)、[test_maker_runner.py](file:///home/jerel/workspace/GitHub/entropy-arb/tests/test_maker_runner.py)、[test_maker_lighter_hedge.py](file:///home/jerel/workspace/GitHub/entropy-arb/tests/test_maker_lighter_hedge.py) |

### 4.2 全量检查与变异验证

- `scripts/check.sh`（全部改动完成后执行）：**766 passed, 1 skipped**（沙盒凭证未配置，与基线一致），19 subtests passed；`mypy` **Success: no issues found in 50 source files**。
- `live/config-maker.yaml` 未修改（仅保留原有的 `ahead_depth_min_usd` 注释差异），`load_maker_config("live/config-maker.yaml")` 校验通过；`ondo-maker.service` 与 `entropy-tickrec.service` 均为 `active`。
- **变异验证（17/17 全杀）**：

| 编号 | 变异目标 | 击杀测试 | 结果 |
| --- | --- | --- | --- |
| M1 | `_on_push` 跳过调度 `_run_push_hedge` | `test_direct_push_hedge_fires_during_inflight_lifecycle_and_before_pull_fills` | KILLED |
| M2 | `Core.step()` 去掉 `_pull_fills` 前的提前对冲 | `test_direct_push_hedge_fires_during_inflight_lifecycle_and_before_pull_fills` | KILLED |
| M3 | `Hedger.has_unknown` 遗漏 `self._in_flight` | `test_has_unknown_is_true_while_place_is_in_flight` | KILLED |
| M4 | `_can_hedge_now()` 遗漏 `self.gate.level < HALT` | `test_direct_push_hedge_fires_during_inflight_lifecycle_and_before_pull_fills` | KILLED |
| M5 | `run_weekend` 忽略 `urgent` 用不可打断 `sleep` | `test_urgent_interrupts_min_step_sec_immediately` | KILLED |
| M6 | `needs_urgent_step()` 遗漏护栏撤单线检查 | `test_needs_urgent_step_detects_pushes_guard_and_touch_breaches` | KILLED |
| M7 | `needs_urgent_step()` 遗漏 `has_pushed_fills` | `test_needs_urgent_step_detects_pushes_guard_and_touch_breaches` | KILLED |
| M8 | `LighterVenue._get` 丢弃 `kwargs["proxy"]` | `test_proxy_propagates_to_rest_signer_keepalive_and_ws_feeds` | KILLED |
| M9 | `LighterVenue.init_signer` 遗漏 `rest_client.proxy` | `test_proxy_propagates_to_rest_signer_keepalive_and_ws_feeds` | KILLED |
| M10 | `LighterBookFeed.run` 丢弃 `ws_kwargs["proxy"]` | `test_proxy_propagates_to_rest_signer_keepalive_and_ws_feeds` | KILLED |
| M11 | `Hedger.step()` 去掉 `band_usd` 持有判断 | `test_band_holds_inside_threshold_hedges_full_diff_on_breach_and_force_bypasses` | KILLED |
| M12 | `Hedger.step()` 去掉 `not force` 逃生条件 | `test_band_holds_inside_threshold_hedges_full_diff_on_breach_and_force_bypasses` | KILLED |
| M13 | `config.py` 去掉 `band_usd >= unhedged_alarm_usd` 校验 | `test_stage2_optional_keys_default_cleanly_validate_and_scale` | KILLED |
| M14 | `_feasible_fair_px` 去掉 `min(hi, max(lo, target))` 钳位 | `test_fair_center_shifts_quotes_with_fair_while_respecting_reward_and_guard_bounds` | KILLED |
| M15 | `_feasible_fair_px` 用 `touch` 替代 `$1000` 墙 `p_wall` | `test_fair_center_shifts_quotes_with_fair_while_respecting_reward_and_guard_bounds` | KILLED |
| M16 | `_feasible_fair_px` 去掉 `guard_place_bps` 下界 | `test_fair_center_shifts_quotes_with_fair_while_respecting_reward_and_guard_bounds` | KILLED |
| M17 | `Core._fair` 忽略 `fair_source == "microprice"` | `test_fair_source_microprice_weights_top_sizes` | KILLED |

## 5. 未验证项与阶段 3 建议参数

1. **未验证项**：
   - 本报告中 `post-speedup` 实盘样本仅 `n=7` 且其中 6 笔落在 `warm_signer` 上线之前；`direct_push_hedge`、`urgent` 唤醒与 `hedge.proxy: "http://127.0.0.1:7898"` 的实盘延迟链需等批准上线并在新录的毫秒数据与账本上实测检验（包括 `SignerClient` 实际走 `rest_client.proxy` 发 `sendTx` 的主网延迟）。
   - `fair_center` 回放目前基于周六 `119.1 min` 单个连续原始帧窗口（成交仅 6–8 笔），尚不足以给出跨周末 `edge` 成本改善的统计学显著性，且未计入重挂频率微升对排队位置（若触顶后队列优先级）的二阶影响。
   - 周末结束后的周二 `/v1/rewards/v2/history` 实际 `makerUSDC` 尚未到账，需据此校准奖励衰减系数 $k$ 并核对两所完整损益与权益变化（误差 $\le \$0.01$）。
2. **阶段 3 推荐验证组（待批准后执行回放与 A/B）**：
   - **候选组 A（纯延迟 + 代理绕行，风险最低）**：`hedge.direct_push_hedge: true`、`hedge.proxy: "http://127.0.0.1:7898"`、`hedge.band_usd: 0.0`、`quote.fair_center: false`。
   - **候选组 B（延迟 + 公允价中心报价，推荐主力）**：组 A + `quote.fair_center: true`、`quote.fair_source: "mid"`（并与 `"microprice"` 对比）、对照 `guard_cancel_bps / guard_place_bps = 1.0/2.0` 与 `1.5/2.5`。
   - **候选组 C（验证用小区间，仅作离线样本外对照）**：组 B + `hedge.band_usd` 在 `$20–$40`（最小单口径）或更小区间，严格按阶段 3 门槛检验 `95% CI` 是否显著优于 `0`。
