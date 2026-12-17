# 07 · 机器数据源适配器与人工核验证据包

**Status:** done

Status: ready-for-agent

**Blocked by:** None（01–06 已合并入 `dev` @ e5ec898；基线 `dev`）

## 背景

06（[xdividend CLI 与适配器](06-xdividend-cli-adapters.md)）交付了 `tools/xdividend.py` 与 `entropy_arb/cross/dividend_sources.py`，但实盘评分所需的关键输入仍为显式 UNKNOWN（见 [t06-evidence](../assets/t06-evidence.md)「Uncovered / residual」）。本票解决其中**能机器获取的部分**，并为**不能自动获取的证据**建立标准化的离线证据包入口。规格仍为[正式规格](../../../docs/strategies/dividend-arbitrage-scanner-spec.md)，只读边界不变。

## 范围

### A. 机器可取的元数据适配器（公开只读接口，新增/补全）

以下接口已于 2026-12-16 实测可用（样本入 `tests/fixtures/`）：

1. **Binance 合约准入**：`GET https://fapi.binance.com/fapi/v1/exchangeInfo`
   - 对 `TRADIFI_PERPETUAL`/`PERPETUAL`：`status`、`contractType`、`baseAsset`、`quoteAsset`、`marginAsset`、`filters` 中的 `LOT_SIZE.stepSize`、`MIN_NOTIONAL.notional`。
   - → `AdmissionEvidence`（`qty_step`、`min_notional`、`native_symbol`、`economic_multiplier` 由 `Market.ct` / 合约面值推得，不能推得时保持 None）。
2. **Binance 预估资金费**：`GET /fapi/v1/premiumIndex?symbol=` 已有；补 `nextFundingTime` → `FundingPoint.settlement_ts`（已知时）。复用现有 adapter，不重复实现。
3. **Binance 特殊资金费结算流水**：`GET /fapi/v1/fundingRate?symbol=&limit=…` 已含 `rateType`（`Regular` | `Special`，官方 changelog 2026-07-23）。→ `SpecialFundingEntry`（`settlement_id` 用稳定键，如 `binance:<symbol>:<fundingTime>:<rateType>`），由 04 的去重规则消费；金额换算口径（费率 × 标记价）需按 04/02 语义处理并在测试中固定，未知标记价留 None。
4. **Hyperliquid 合约元数据**：`POST /info {"type":"metaAndAssetCtxs","dex":"io"}`（以及 `hl`、`xyz`）已有 ctx 解析；补 universe 的 `szDecimals`、`maxLeverage`、`marginTableId`（步长 = `10^-szDecimals` → `AdmissionEvidence.qty_step`；最低名义 HL 无公开字段 → None/UNKNOWN；`markPx` 已有）。
5. **Arcus 合约元数据**：`GET https://api.arcus.xyz/v1/markets` → `baseAsset`、`fullAssetName`、`stepSize`、`minOrderSize`、`minOrderNotional`、`effectiveMakerFeePpm`/`effectiveTakerFeePpm`、`initialMarginFraction`、`maintenanceMarginFraction`、`nextFundingAt`、`upcomingCorporateActions`。→ `AdmissionEvidence` + 费率/保证金输入（缺失留 None）。
6. **Arcus 公司行动**：`/v1/corporateActions/{market}` 已验证可按 `marketDisplayName` 或 `marketId` 取（`SPY-USD`、`23` 均 200）；`EWY-USD` 当前 400 需在健康输出中可见。已复用 `parse_arcus_actions`；若接口返回金额字段则解析，否则保持 UNKNOWN。

要求：每个 adapter 只读、可注入 fetcher、离线 fixture 测试、现有 UNKNOWN/never-zero 语义不变；连接失败/畸形 payload 可见原因，不得静默跳过。新增或改动的模块进 `scripts/check.sh` mypy 枚举。

### B. 证券主数据与费用假设（配置，不猜）

- `security_master.yaml`（新配置文件，位置与 `record/` 约定一致，写入 `config.example.yaml` 或 `record/` 示例）：
  - 每个标的：`security_id`、`issuer`、`share_class`、`leverage_direction`、`leverage_multiple`、`split_version`、`native_symbol`（venue→合约）、来源与核验时间。未知字段省略 → 进入 `AdmissionEvidence` 为 None（准入拒绝，不猜）。
  - 每条记录带 `verified_ts`；过期证据（`evidence_expires_ts`）按 02 拒绝。
- 费用档位配置（`--fee-profile` 路径或配置节）：每家场所的 taker/maker 费率与折扣；缺省不假设 0，缺失 → `RoundTripInputs` 对应费用 None（UNKNOWN）。

### C. 离线证据包导入（不能机器取的部分）

`--evidence-dir <dir>` 读取规范化证据包（JSON/YAML，格式在票内或 evidence 文件定义，含示例），向 CLI 提供：

- `events/*.json`：`EventRevision` 字段 + `raw_snapshot`（文件路径 + SHA256）+ `source_ref` + `published_ts`/`received_ts`/`received_seq` + 可选 `reviewed_by`/`reviewed_at`。
- `leg_rules/*.yaml`：规范化 `LegRule` 证据（`compensation`、`component_kinds`、`eligibility_verified`、`exclusion_verified`、`evidence_expires_ts`、`source_ref`）。只有原文明确写不补时 `EXPLICIT_NONE`；模糊/旧/缺证据保持 UNKNOWN。
- `clocks/*.json`：`LegClock`（增仓限制区间、停牌、资格区间、常规/特殊结算点、观察解锁），原始时区保留、UTC 转换走 03。
- `exits/*.json`：`ExitEvidence` + 退出价差假设；无可靠证据不得伪造。
- `special_funding/*.json`：特殊资金费流水（含 `settlement_id`），同一秒常规结算必须保留（04 去重语义）。
- 导入时校验：缺 `source_ref`、缺 `raw_snapshot`、SHA256 不匹配、结构不合 schema → 该条降为不可见/UNKNOWN 并在 `sources` 健康输出里列原因；不得静默丢弃。

原始快照目录约定：`evidence/<source>/<id>/raw.*` + `manifest.json`；不得放入凭据。

## 验收清单

- [ ] 新增 adapter 全部离线 fixture 测试（录制自 2026-12-16 的公开响应）；畸形/超时/缺字段 → UNKNOWN + 原因。
- [ ] `security_master.yaml` 与费用配置加载、校验、过期拒绝测试；缺文件/缺项 → 显式 UNKNOWN，不静默 0。
- [ ] 证据包导入：合法包端到端驱动 `tools/xdividend.py --once` 产出与库 `evaluate()` 一致的评分；坏包（SHA 不符/缺来源/过期）可见原因并阻断升级。
- [ ] EWY 样例：用证据包 + 真实 Binance/HL/Arcus 元数据（离线录制样本）复现 T05 时序与 T07 算术；EWY 明确标注为时序/算术回归，不是独立事件验证。
- [ ] 变异证明按 CODING_STANDARDS.md（每个新门/不变量一行变异打红并记录 file:line）。
- [ ] `scripts/check.sh` 全绿；运行证据与未覆盖项写 `.scratch/dividend-arbitrage-scanner/assets/t07-evidence.md`。

## 不做

- 不改生产门禁/配置、不下单、不启停服务。
- 不猜测 HTML/PDF 解析（归 08 票）；本票只收已核验结构的 JSON 接口与规范化证据包。

## Answer

新增只读机器元数据适配器与人工核验证据包入口（不猜字段、不静默置零，未触生产门禁/下单/服务控制）：

- `entropy_arb/cross/dividend_metadata.py`：Binance `exchangeInfo`（EWYUSDT 实测 `TRADIFI_PERPETUAL/TRADING`、`LOT_SIZE.stepSize=0.01`、`MIN_NOTIONAL=5`、乘数取 `Market.ct`；status/contractType/base/quote 门禁，缺 filter→None+原因）、Binance `fundingRate` 仅 `rateType=Special` 产出 `SpecialFundingEntry`（稳定键 `binance:<symbol>:<ms>:<rateType>`，金额 `-side*rate*mark`，缺 markPrice→None，Regular 行不混入、计数可见；04 去重保留）、HL `metaAndAssetCtxs`（`szDecimals → 10^-sz` 步长、`maxLeverage/marginTableId`、ctx mark/funding/oracle；HL 无公开最低名义→None+`hl_min_notional_unpublished`，02 因此拒绝 HL 腿）、Arcus `/v1/markets`（SPY-USD 实测 shape：baseAsset/fullAssetName/stepSize/minOrderSize/minOrderNotional/effective fee ppm/margin fractions/nextFundingAt/upcomingCorporateActions；EWY 当前不在 92 个市场中→`arcus_market_absent:EWY-USD` UNKNOWN）、Arcus corporateActions 400 可见（`SourceFetchError` 点名 `arcus_corporate_actions_http_400:EWY-USD`，`CalendarPoller` health 展示；SPY 200 复用现有 `parse_arcus_actions`）。Binance premiumIndex 复用既有 adapter，补测缺 `nextFundingTime` 保持 None+UNKNOWN。全部只读、可注入 fetcher；畸形/超时/缺字段→显式 UNKNOWN+原因。
- `entropy_arb/cross/dividend_evidence.py`：`security_master.example.yaml` / `fee_profile.example.yaml` 示例与加载器（缺文件/缺字段→None/UNKNOWN+可见原因；`evidence_expires_ts` 交由 02 拒绝；费用率按 VWAP 在 `evaluate` 换算，缺 venue/费率→费用 None 降级阻断）；`--evidence-dir` 证据包导入（events/leg_rules/clocks/exits/special_funding，逐条校验 `source_ref`、`raw_snapshot{path,sha256}` 与 schema，坏条目不进入域对象且原因列在 `sources.evidence_pack.rejected` + WARN 日志；不静默丢弃）。证据包格式与原始快照 `<source>/<id>/raw.*` + `manifest.json` 约定写入 `assets/t07-evidence.md`。
- `tools/xdividend.py`：新增 `--security-master`、`--fee-profile`、`--evidence-dir`；live builder 无显式 admissions 时按实测元数据构造 `AdmissionEvidence` 并在 `sources.metadata:*` 记录；`_live_main` 将证据包修订并入 builder 让包内事件也取资金费，并统一应用证据/主数据/费率覆盖。`PairScenario` 新增可选 `long_fee_bps/short_fee_bps`，`AdmissionEvidence.leverage_direction` 允许 None 并在 `admit_pair` 以 `leverage_direction_unknown` 拒绝；既有 API 兼容。
- 测试：`tests/test_dividend_metadata.py`（24）+ `tests/test_dividend_evidence.py`（35）共 59 条离线 fixture 测试。EWY 样例包明确标注为时序/算术回归样本（非独立事件验证）：T05 00:00:44 定版→截止 00:30、`seconds_left=1756`、00:31 到达无开仓提示；T07 通过导入包规则/特殊资金费/退出证据 + 费率档位复现净收益 3.9516985（容差 1e-5，固定四笔费用合计 0.2426715）。CLI `--once` 产出与库 `evaluate(apply_evidence_inputs(...))` 逐字段一致；坏 SHA/缺来源/过期规则/缺费率均可见原因并阻断升级。
- 验证：`scripts/check.sh` 全绿 **1121 passed, 4 skipped**（跳过明细：1x live xdividend smoke、1x Ondo sandbox creds、2x spy sampled depth），19 subtests passed；mypy clean **68 source files**（新增两模块已入 `scripts/check.sh` 枚举）。54 行有效变异证明见 `assets/t07-evidence.md`（含每行 file:line 与失败断言）。
- 未覆盖/残余：HL 最低名义无公开来源，实盘 HL 准入仍 UNKNOWN（样例 CLI 测试以测试专用 min_notional 才走通升级路径，已明示）；Arcus 当前无 EWY 市场/公司行动（400 可见）；Binance fundingRate 特殊结算仅作为 adapter+证据包输入，未自动挂到实时情景（缺事件窗口过滤）；保证金 adverse move 无机器来源保持 UNKNOWN；发行方/OCC HTML/PDF parser 与独立事件验证留 08。

