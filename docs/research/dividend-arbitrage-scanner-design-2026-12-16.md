# EWY 型分红套利扫描与监控系统设计方案

- **日期**：2026-12-16
- **状态**：设计稿（未实施）
- **背景复盘**：[EWY 大额分红跨所套利复盘（修订版）](ewy-dividend-arbitrage-20261215.md)
- **近期事件排期**：[2026 年 12 月下旬各所 TradFi 永续分红与资本利得重点监控排期](tradfi-perp-dividend-watch-2026-12-15.md)

## 1. 目标与机会定义

扫描并监控「同一标的跨交易所除息处理不同」产生的确定性价差机会，形态为：

- **补偿所做多腿**：除息时现金/特殊资金费补齐价格跌幅，净额约 0，只承担对冲方向风险；
- **不补偿所做空腿**：无现金调整，吃除息跌幅，扣除「入场折价 + 持有期资金费 + 手续费 + 滑点」后的残差即利润；
- 杠杆 ETF 被补偿所排除在名单外时，反向拼腿：美股现货（或确认提供现金补偿的场所）做多 + 不补偿永续做空（现货腿须计 30% 股息预扣税）。

机会成立的前提条件（EWY 复盘结论）：**分红率 > 不补偿所的价格带上限 + 窗口内资金费上限**，即市场机制上无法把分红完全吸收干净。本系统不预测方向，只捕捉规则与机制造成的残差。

## 2. 现有基础与缺口

### 2.1 已有可复用

| 组件 | 现状 | 复用方式 |
|---|---|---|
| `tools/xcollect.py` 全市场盘口采集 | 两实例在跑（主实例 10s/42 标的/150 市场；1s 实例 ANT 等 7 标的/27 市场），20 档盘口 + `age_ms`，按日 gzip | 新增专用实例只采 watchlist 标的（含 CEX venues） |
| `tools/collect.py` 分钟配对采集 | 11 组合在跑（io 对 lighter/lighter-rh/tradexyz），产出 premium/可执行 edge 的分钟聚合 | 监控已选定配对的价差漂移与收敛（退出信号） |
| `entropy_arb/maker/corporate.py` 公司行动门禁 | SPY 在用，数据源为 Arcus 公开 `corporateActions`（含 `CASH_DIVIDEND` 类型），当前解析丢弃金额字段 | 扩展为多源事件日历；同一份 watchlist 泛化到所有 io/xyz/lighter 配对做禁开窗（防守闭环） |
| `xlive --paper` 纸端执行 | 在跑（ANT 配置） | 套利配对逻辑先纸上验证再谈实盘 |
| `docs/research/tradfi-perp-dividend-watch-2026-12-15.md` | 已人工整理 12 月下旬排期 | 作为雷达第一版的种子数据与验收样例 |

### 2.2 缺口（需要新建的）

1. **事件雷达**：无任何代码跟踪分红/资本利得事件（金额、除息日、来源状态）。
2. **CEX 盘口**：xcollect 默认不发现 Binance/Bybit/OKX/Gate/MEXC（须显式 `--venues`），当前两实例都没开——EWY 的币安腿本地根本没有盘口录制，只能靠交易所 K 线 API 事后回查。
3. **资金费记录**：所有现有采集器都不记录 funding，而资金费是 Net Edge 的最大成本项之一。
4. **规则矩阵**：谁补、谁不补、谁排除，无任何确认过的结构化记录，全在人脑与公告里。

## 3. 系统架构（四层）

```
第1层 事件雷达（离线·每日）        第2层 规则矩阵（先验·人工维护）
  issuer 日历 / OCC / Arcus    ──►    venue × 标的类型 分类表
  xcollect --discover（含CEX）        每事件以最新公告复验覆盖
                │                              │
                └──────────┬───────────────────┘
                           ▼
                  dividend_watchlist.yaml
                  （标的/除息时刻/D区间/场所/建议配对/状态）
                           │
              ┌────────────┴────────────┐
              ▼                         ▼
第3层 行情监控（在线·仅watchlist）   第4层 评分·告警·执行纪律
  xcollect 专用实例(盘口20档)        NetEdge 实时计算（10s tick）
  funding 轮询器（分钟级，只拉名单）   阈值告警 + T-minus 时间表
  collect.py 分钟配对（退出信号）     纸端验证 → 人工确认执行
```

### 3.1 第 1 层：事件雷达

**输入源**：

- **发行方分配日历**：iShares / Vanguard / SPDR / Direxion / ProShares / Tradr / GraniteShares 的 distribution schedules 与每年 11 月发布的 Preliminary Capital Gains Estimates（11–12 月是年底资本利得潮的主矿源，2026 年 EWY 在 11-10 已有 6.5%+ 预警）；
- **OCC Information Memos**：美股特别股息（special dividend）、拆股等公司行动公告流；
- **Arcus `corporateActions`**：本仓门禁已在用，扩展为批量拉取已上架标的，并解析金额字段（若接口提供）。

**过滤规则**（全部满足才进名单）：

1. 预估分配率**下限** ≥ 2–3%（常规 0.3–0.5% 季度股息覆盖不了资金费与滑点）；
2. 除息时刻在 21 天内；
3. 交易所宇宙中存在可拼配对：补偿场所上架 + 不补偿场所上架，或杠杆排除情形下美股现货腿可用；
4. 标的身份核验通过（同名冲突是真实事故源：如 `STXX` 的 2X ETF 与 STEELCASE 同名，须按价格量级与 native id 双核）。

**输出**：`dividend_watchlist.yaml`（见 §4 数据模型），状态从 `estimated` 随官方公告推进到 `final`。

### 3.2 第 2 层：规则矩阵

先验分类（2026-12 EWY 事件核实结论，仅作候选先验，每事件须以最新公告复验）：

| 场所 | 普通 ETF/股票 | 杠杆/加密挂钩 ETF | 结算形态 |
|---|---|---|---|
| Binance | ✅ 补 | ❌ 明确排除 | 特殊资金费，结算时刻执行 |
| OKX | ✅ 补 | 待逐事件核 | 停牌现金调整 |
| Bitget | ✅ 补（2026-12-12 起覆盖 ETF） | 待逐事件核 | 资金费 |
| Gate | ✅ 补 | 待逐事件核 | 资金费 |
| Bybit | ❌ 不补 | ❌ 不补 | 价格 + 资金费吸收 |
| Hyperliquid（xyz/io） | ❌ 不补 | ❌ 不补 | 价格+资金费，部分场所受价格带钳制 |
| Lighter / Lighter-RH | ❌ 不补 | ❌ 不补 | 价格 + 资金费 |
| Arcus | ❌ 不补（观察中） | ❌ | — |

复验要点（公告原文逐项核）：补偿金额口径（是否含资本利得、税前全额还是扣预扣税）、结算时刻、是否转只减仓及其提前量、杠杆上限调整、排除名单更新。EWY 的教训：币安最终金额公告在结算前 1 小时（00:00:44Z）才落地、只减仓提前 30 分钟（00:30Z），所以「以最终值定价」的窗口天然只有约 1 小时，雷达必须在预估阶段就把候选配对准备好。

### 3.3 第 3 层：行情监控（在线，仅 watchlist）

**盘口**：新开专用 xcollect 实例（与现有实例分开、独立 `--out`，避免污染主宇宙数据）：

```
.venv/bin/python tools/xcollect.py \
  --symbols <watchlist 符号文件> \
  --venues binance,bybit,okx,gate,mexc \
  --interval 10 --out logs/xbooks-div
```

要点：

- 默认宇宙已含 HL 全部 dex（含 io/xyz）、lighter、lighter-rh、arcus；加 `--venues` 补齐 CEX，扫描默认不含 CEX 是现有最大缺口；
- `--symbols` 白名单是流量控制阀（xcollect 的流量由订阅市场数决定、与采样间隔无关）：只订阅 watchlist 标的，事件过后自动退出名单；
- 已有 20 档/$25k 截断足够算目标小额仓位的可成交 VWAP 与滑点。

**资金费轮询器**（新建，分钟级，只拉名单内 venue×标的）：

| 场所 | 接口 | 取值 |
|---|---|---|
| Binance | `GET /fapi/v1/premiumIndex` / `fundingRate` | 下一期费率与标记价、距结算小时数 |
| OKX | `GET /api/v5/public/funding-rate` | 下一期费率 |
| Hyperliquid | `POST /info {"type":"predictedFunding"}` / `fundingHistory` | 下一小时费率（可核对封顶值） |
| Bybit / Gate / Bitget | 各自公开 funding-rate 接口 | 下一期费率 |

注意记录机制参数：各所资金费上限（HL 的实际封顶约 −0.311%/h 由 premium −5% 价格带决定；io:EWY 曾顶格 −0.5%/h）与价格带——封顶值决定「分红能否被资金费通道吸收干净」，是机会判定的一等公民。

**分钟配对**（已有）：候选配对若已在 `collect.py` 11 组合内，直接用其分钟 premium 作退出收敛信号；不在的由 xcollect 盘口自算等价量。

### 3.4 第 4 层：评分、告警、执行纪律

每个候选配对、每个 tick（10s）计算（S_comp 为补偿腿卖一价，B_non 为不补偿腿买一价）：

```
NetEdge/份 = D_est_low
           − (S_comp − B_non)
           − E[持有期不补偿腿资金费]     # 现行费率 × 剩余结算次数，封顶修正
           ± 补偿腿常规资金费           # 通常小量，符号以接口为准
           − 双边手续费（按 venue 费率表 × 目标量）
           − 按盘口深度算的目标量滑点
```

告警条件（建议初值，纸端校准后调整）：

- `NetEdge ≥ 2.5–3%` 且连续 ≥3 tick → 机会告警，附双腿报价、盘口深度、剩余结算次数；
- 不补偿腿最优买盘深度 < 目标量 50% 或其 premium 触价格带极值 → 「入口冻结」告警（EWY 在 xyz 上正是此状态，纸面利润不可成交）；
- T−72h / T−36h / T−2h / T−30min 四级时间表提醒（最终金额复验、开始建仓窗口、最终值确认、转只减仓）。

执行纪律（与 EWY 复盘一致，写进操作清单而非代码自动执行，第一阶段人工确认）：

- 入场窗口除息前 18–36h 分批 TWAP，杠杆 ≤2–3x、保证金缓冲 ≥25%；
- 以发行方预估**下限**做压力测试（币安初版估算曾低估 29%，反向高估同样可能，差额不补发）；
- 退出：盯双腿价差收敛回正常区间后**双腿同步 TWAP 一起平**，禁止拆腿裸奔（拆腿平仓在 EWY 测算中虚增了约 $5.5 万方向性盈利）；
- 终止条件：补偿资格被公告取消、D 下修至阈值下、任一腿先行转只减仓且无法对冲。

## 4. 数据模型：`dividend_watchlist.yaml`

```yaml
events:
  - symbol: EWY                # canonical 名，须与 xcollect aliases 对齐
    ex_ts: "2026-12-15T14:30:00Z"   # 除息时刻（交易所结算口径须另记 settlement_ts）
    settlement_ts: "2026-12-15T01:00:00Z"
    amount:
      low: 13.02               # 预估区间下限（USD/份），压力测试用
      high: 16.081677
      final: 16.081677         # null = 未定；定版后回填并记来源时间
      source: "iShares distribution table / OCC #60513"
    rate_est_pct: 11.5
    venues:                    # 先验分类 + 复验状态，逐事件维护
      binance:  {listed: true,  compensate: true,  verified_at: null}
      okx:      {listed: true,  compensate: true,  verified_at: null}
      xyz:      {listed: true,  compensate: false}
      io:       {listed: true,  compensate: false}
      lighter:  {listed: true,  compensate: false}
    pairings:                  # 建议配对（可人工增删）
      - {long: binance, short: io, note: "1小路径：T-1h 最终值落地后入场"}
      - {long: binance, short: xyz, note: "xyz 受 -5% 价格带钳制，深度冻结风险"}
    status: estimated          # estimated | final | expired | rejected
```

## 5. 实施路线（最小落地顺序）

1. **离线雷达脚本 + watchlist 种子文件**：三个输入源（issuer 页/OCC/Arcus）→ universe 过滤（含 CEX discover）。验收样例：能自动生成 `docs/research/tradfi-perp-dividend-watch-2026-12-15.md` 已人工整理的清单条目（SNDQ 12-17、PBR 12-23、12-28/29 杠杆批次），且 yield <2% 的条目被正确丢弃。
2. **funding 轮询器 + NetEdge 评分器**：评分器直接读 `logs/xbooks-div` 的 join 语义（同 ts 两腿文件对齐），输出每 tick 的配对评分表；先做只读告警，不接执行。
3. **EWY 回放验证**：用交易所公开历史 API（币安 K 线/资金费、HL candleSnapshot/fundingHistory）回放 2026-12-15 00:00–01:00Z，按同一公式复现出「io 腿 1 小时路径约 $1–2/份、xyz 腿纸面约 $7/份但不可成交」的结论，与复盘数值对账。
4. **纸端闭环**：评分器输出接 `xlive --paper` 的配对逻辑或离线模拟，双腿同步退出规则先行验证。
5. **防守泛化**：同一份 watchlist 喂公司行动门禁，把 SPY 的禁开窗推广到全部 io/xyz/lighter 配对（EWY 分钟采集组合在除息日会被价格带硬脱钩击穿，这是已发生的实测事实）。

## 6. 风险与待决策

- **CEX 常驻流量**：第 3 层若把 Binance/OKX 等实时流常驻订阅，增量流量主要取决于订阅方式（多数 CEX 可一条 socket 订多市场，成本远低于 Lighter 逐市场订阅）——需实测后再定常驻 vs 仅事件窗口开启。原则：只在 watchlist 活跃窗口（除息前 72h）开启专用实例。
- **规则漂移**：各所补偿规则仍在迭代（Bitget 12-12 才扩 ETF、HL 事后限开仓），规则矩阵必须带 `verified_at` 并在每次事件后复核，过期先验不得直接用于下单。
- **流动性是第一约束**：多数不补偿腿的盘口深度在几千美元量级，Net Edge 必须按目标仓位从盘口算滑点后才成立；1 档价套算会系统性高估。
- **公告时点风险**：最终金额可能在结算前 1 小时才定版（EWY 实测），预估阶段入场本质上是在用下限买保险，仓位与杠杆须按此定价。

## 7. 验收标准

- [ ] 雷达能从三源输入生成含 EWY（回测）、SNDQ、PBR、12-29 批次的 watchlist，字段完整（除息/结算时刻、D 区间、场所分类、来源）；
- [ ] 评分器对 EWY 回放复现复盘结论（io 腿 1h 路径估费后约 $1.0–1.9/份、xyz 腿深度冻结告警触发）；
- [ ] watchlist 事件期开始前 72h，xbooks-div 实例自动开始记录、事件后自动停止，流量增量可由 `markets.json` 订阅数复核；
- [ ] 门禁泛化后，任一 watchlist 标的的 io/xyz/lighter 配对在除息窗口禁开可验证（以 EWY 2026-12-15 08:00–09:04 CST 脱钩段回放为用例）。
