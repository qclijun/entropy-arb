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

2026-12-17 两轴审查修复轮（分支 `feat/dividend-07-review-fixes`，基线/集成前沿 `1a210ce`；只读边界不变：无写入/下单/生产配置/服务控制，无伪造载荷，无 HTML/PDF parser）：

- **P1-1 证券主数据覆盖清除机器准入门（已修）**：`AdmissionEvidence` 新增 `listing_ok`（默认 True 兼容旧调用）；`admission_evidence_from_spec` 透传 `spec.listing_ok`；`admit_pair` 对 False 追加 `listing_not_ok:<market_id>`；`apply_evidence_inputs` 在 `listing_ok=False` 时保留原 `verified_ts`（None）与 `listing_ok`，不再被 master 的 `verified_ts` 复活，失败原因仍在 `source_ref`。测试 `test_security_master_overlay_does_not_resurrect_failed_listing_gate`（Binance SETTLING 失败后仍拒；有效 TRADING 对照经 master 覆盖后通过）与 `test_security_master_overlay_sets_field[*]`。
- **P1-2 证据包缺时间/序号字段静默置 0（已修）**：`_req_int` 强制事件 `published_ts`/`received_ts`/`received_seq`、leg_rule `received_ts`/`received_seq`、clock `received_seq` 必须为非空整数；缺失/None -> `schema_invalid:ValueError:missing required integer field <field>` 进入 `rejected` + `WARN evidence_record_rejected`，不再 default 0。测试 `test_evidence_pack_missing_time_sequence_fields_rejected[*]`、`test_evidence_pack_null_time_sequence_fields_rejected[*]`。
- **P2-3 未匹配 `special_funding` 静默丢弃（已修）**：`apply_evidence_inputs` 将未匹配记录写入 `DividendView.unapplied_evidence`（`special_funding_unmatched:<event>:<market>:side=<±1>:<settlement_id>`）；`evaluate` 写入 `DataHealth.reasons`（`evidence_unapplied:*`）；CLI 合并到 `sources.evidence_pack.unapplied` 并打印 `WARN evidence_unapplied ...`。测试 `test_evidence_pack_unmatched_special_funding_visible_reason`、`test_cli_unmatched_special_funding_in_sources_and_warn`。
- **P2-4 Arcus 费率/保证金输入只解析未接线；maker_bps（已处置）**：`build_live_view` 保留 `metadata_specs`：Arcus `taker_fee_bps` 写入 `PairScenario.long_fee_bps/short_fee_bps` 走既有 VWAP 费用路径；`maintenance_margin_fraction`/`initial_margin_fraction`+`markPrice` -> `MarginPressureInput`（adverse move 仍 None，不伪造；在 breakdown 显式 `margin_pressure_unknown` + `margin_input_unknown:adverse_move`）；`metadata:<market>` 健康输出补 fee/margin 字段。fee profile 覆盖仅在 profile 有费率时生效，缺 venue 不再抹掉交易所公布费率。`maker_fee_bps`/`maker_bps` 保留并文档说明仅用于 profile 完整性（v1 开平仓均为 taker VWAP，不使用 maker 费率）。测试 `test_live_builder_wires_arcus_long_leg_fee_bps` / `..._short_leg_fee_bps` / `..._margin_inputs_unknown_visible`。
- **P2-7 证据文件/快照大小上限（已修）**：`MAX_EVIDENCE_FILE_BYTES = 8 MiB` 默认，`load_evidence_pack(..., max_file_bytes=...)` 可配；记录文件在哈希/读取前、raw_snapshot 在哈希前先 `stat()` 检查；超限记录以 `record_file_too_large:<size>><max>` / `raw_snapshot_too_large:<rel>:<size>><max>` 拒绝，不整读/OOM；`_sha256_file` 改 64KiB 流式。测试 `test_evidence_pack_oversized_record_file_rejected_visible`、`test_evidence_pack_configurable_max_file_bytes_rejects`、`test_evidence_pack_oversized_raw_snapshot_rejected`。
- **P2-8 代码异味（处置）**：security_master/fee_profile 加载脚手架抽为 `_read_yaml_root`（原因串不变，现有测试全绿）；`build_live_view` 与 `predicted_for` 的 venue 分派未合并（元数据抓取的缓存键/回退/UNKNOWN 来源与资金费预测不同，强行去重会遮蔽分支），按审查意见记录跳过并写入 `assets/t07-evidence.md`。
- **P1-5 变异证明（已补）**：新增 49 行一行变异（`assets/t07-evidence.md` 第 55–103 行，并把原 54 行 file:line 映射到当前行号；共 103 行），覆盖审查点名的 listing 门、security-master 逐字段覆盖（security_id/issuer/share_class/leverage_direction/leverage_multiple/split_version/verified_ts/evidence_expires_ts/native_symbol/source_ref 及 qty_step/min_notional/economic_multiplier 保留）、fee-bps 覆盖、missing_raw_snapshot / missing_raw_snapshot_sha256（含 path）、margin_pressure_input_from_spec、`test_cli_fee_profile_missing_venue_blocks_upgrade`、`test_evidence_pack_missing_funding_unknown_blocks_upgrade`、`test_arcus_corporate_actions_400_visible_in_poller_health`、Binance/HL/Arcus（含 fundingRate）畸形 payload 分支，以及本轮新修复（listing 门覆盖保护、缺失/None 时间序号拒绝、未匹配 special 可见、Arcus 接线、大小上限）。每行均实测 RED 后从字节备份还原；新增 49 行清单：

| # | file:line | one-line mutation -> expected failure | test |
|---|---|---|---|
| 55 | `entropy_arb/cross/dividend_metadata.py:412` | `if not spec.listing_ok:` -> `if False:`; fail: AssertionError: assert 100 is None \| E + where 100 = AdmissionEvidence(market_id='binance.EWY', native_symbol='EWYUSDT', | `test_binance_exchange_info_non_trading_or_unsupported_contract_rejected` |
| 56 | `entropy_arb/cross/dividend_metadata.py:431` | `listing_ok=spec.listing_ok)` -> `listing_ok=True)`; fail: AssertionError: assert True is False \| E + where True = AdmissionEvidence(market_id='binance.EWY', native_symbol='EWYUSD | `test_security_master_overlay_does_not_resurrect_failed_listing_gate` |
| 57 | `entropy_arb/cross/dividend_events.py:502` | `if not ev.listing_ok:` -> `if False:`; fail: assert False \| E + where False = any(<generator object test_security_master_overlay_does_not_resurrect_failed_listing_ga | `test_security_master_overlay_does_not_resurrect_failed_listing_gate` |
| 58 | `entropy_arb/cross/dividend_evidence.py:891` | `verified_ts=(fields["verified_ts"] if a.listing_ok                              else a.verified_ts),` -> `verified_ts=fields["verified_ts"],`; fail: AssertionError: assert 1797206400 is None \| E + where 1797206400 = AdmissionEvidence(market_id='binance.EWY', native_sym | `test_security_master_overlay_does_not_resurrect_failed_listing_gate` |
| 59 | `entropy_arb/cross/dividend_evidence.py:897` | `listing_ok=a.listing_ok,` -> `listing_ok=True,`; fail: AssertionError: assert True is False \| E + where True = AdmissionEvidence(market_id='binance.EWY', native_symbol='EWYUSD | `test_security_master_overlay_does_not_resurrect_failed_listing_gate` |
| 60 | `entropy_arb/cross/dividend_evidence.py:891` | `verified_ts=(fields["verified_ts"] if a.listing_ok                              else a.verified_ts),` -> `verified_ts=None,`; fail: assert None == 1234 \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_sets_field[verified_ts-1234] | `test_security_master_overlay_sets_field[verified_ts-1234]` |
| 61 | `entropy_arb/cross/dividend_evidence.py:894` | `native_symbol=(fields["native_symbol"]                                if fields["native_symbol"] is not None                                else a.native_symbol),` -> `native_symbol=a.native_symbol,`; fail: AssertionError: assert 'EWYUSDT' == 'MASTER_EWY' \| E - MASTER_EWY \| E + EWYUSDT | `test_security_master_overlay_sets_field[native_symbol-MASTER_EWY]` |
| 62 | `entropy_arb/cross/dividend_evidence.py:898` | `source_ref=_join_refs(                     a.source_ref or "", str(fields["source_ref"] or ""))))` -> `source_ref=a.source_ref))`; fail: assert False \| E + where False = all(<generator object test_security_master_overlay_sets_field.<locals>.<genexpr> at 0x7 | `test_security_master_overlay_sets_field[source_ref-expected9]` |
| 63 | `entropy_arb/cross/dividend_metadata.py:428` | `qty_step=spec.qty_step, min_notional=spec.min_notional,` -> `qty_step=None, min_notional=spec.min_notional,`; fail: assert None == 0.01 \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_sets_field[qty_step-0.01] | `test_security_master_overlay_sets_field[qty_step-0.01]` |
| 64 | `entropy_arb/cross/dividend_metadata.py:428` | `qty_step=spec.qty_step, min_notional=spec.min_notional,` -> `qty_step=spec.qty_step, min_notional=None,`; fail: assert None == 5.0 \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_sets_field[min_notional-5.0] | `test_security_master_overlay_sets_field[min_notional-5.0]` |
| 65 | `entropy_arb/cross/dividend_metadata.py:427` | `economic_multiplier=spec.economic_multiplier,` -> `economic_multiplier=None,`; fail: assert None == 1.0 \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_sets_field[economic_multiplier | `test_security_master_overlay_sets_field[economic_multiplier-1.0]` |
| 66 | `entropy_arb/cross/dividend_evidence.py:965` | `long_fee_bps=(long_bps if long_bps is not None                               else s.long_fee_bps),` -> `long_fee_bps=None,`; fail: assert None == 5.0 ± 5.0e-06 \| E comparison failed \| E Obtained: None | `test_fee_profile_overlay_sets_leg_bps[long_fee_bps-5.0]` |
| 67 | `entropy_arb/cross/dividend_evidence.py:967` | `short_fee_bps=(short_bps if short_bps is not None                                else s.short_fee_bps)))` -> `short_fee_bps=None))`; fail: assert None == 4.5 ± 4.5e-06 \| E comparison failed \| E Obtained: None | `test_fee_profile_overlay_sets_leg_bps[short_fee_bps-4.5]` |
| 68 | `entropy_arb/cross/dividend_evidence.py:967` | `short_fee_bps=(short_bps if short_bps is not None                                else s.short_fee_bps)))` -> `short_fee_bps=(short_bps if short_bps is not None                                else 0.0)))`; fail: assert True is False \| FAILED tests/test_dividend_evidence.py::test_cli_fee_profile_missing_venue_blocks_upgrade | `test_cli_fee_profile_missing_venue_blocks_upgrade` |
| 69 | `entropy_arb/cross/dividend_evidence.py:390` | `reasons.append("missing_raw_snapshot_sha256")` -> `pass`; fail: AssertionError \| FAILED tests/test_dividend_evidence.py::test_evidence_pack_missing_raw_snapshot_sha256_rejected | `test_evidence_pack_missing_raw_snapshot_sha256_rejected` |
| 70 | `entropy_arb/cross/dividend_evidence.py:387` | `reasons.append("missing_raw_snapshot_path")` -> `pass`; fail: AssertionError \| FAILED tests/test_dividend_evidence.py::test_evidence_pack_missing_raw_snapshot_path_rejected | `test_evidence_pack_missing_raw_snapshot_path_rejected` |
| 71 | `entropy_arb/cross/dividend.py:437` | `if scen is None:                         blockers.append("scenario_unknown")` -> `if False:                         blockers.append("scenario_unknown")`; fail: assert False \| E + where False = any(<generator object test_evidence_pack_missing_funding_unknown_blocks_upgrade.<locals | `test_evidence_pack_missing_funding_unknown_blocks_upgrade` |
| 72 | `entropy_arb/cross/dividend_sources.py:481` | `self._last_error = f"{type(exc).__name__}:{exc}"` -> `self._last_error = ""`; fail: assert False \| E + where False = any(<generator object test_arcus_corporate_actions_400_visible_in_poller_health.<locals | `test_arcus_corporate_actions_400_visible_in_poller_health` |
| 73 | `entropy_arb/cross/dividend_metadata.py:150` | `return _unknown_spec(market, src, "binance_exchange_info_malformed")` -> `return _unknown_spec(market, src, "binance_exchange_info_bad")`; fail: assert False \| E + where False = any(<generator object test_binance_exchange_info_malformed_payload_is_unknown.<locals>. | `test_binance_exchange_info_malformed_payload_is_unknown` |
| 74 | `entropy_arb/cross/dividend_metadata.py:224` | `return FundingRateParse(reasons=(f"{UNKNOWN}:funding_rate_payload_not_list",))` -> `return FundingRateParse()`; fail: assert False \| E + where False = any(<generator object test_binance_funding_rate_malformed_payload_and_rows_visible.<loc | `test_binance_funding_rate_malformed_payload_and_rows_visible` |
| 75 | `entropy_arb/cross/dividend_metadata.py:275` | `return _unknown_spec(market, src, f"hl_coin_absent:{market.native}")` -> `return _unknown_spec(market, src, f"hl_unknown:{market.native}")`; fail: assert False \| E + where False = any(<generator object test_hl_meta_ctx_missing_coin_or_malformed_is_unknown.<locals>.<g | `test_hl_meta_ctx_missing_coin_or_malformed_is_unknown` |
| 76 | `entropy_arb/cross/dividend_metadata.py:316` | `return _unknown_spec(market, src, "arcus_markets_malformed")` -> `return _unknown_spec(market, src, "arcus_markets_bad")`; fail: assert False \| E + where False = any(<generator object test_arcus_markets_malformed_is_unknown.<locals>.<genexpr> at 0x7 | `test_arcus_markets_malformed_is_unknown` |
| 77 | `entropy_arb/cross/dividend_evidence.py:530` | `published_ts=_req_int(data, "published_ts"),` -> `published_ts=_int_strict(data.get("published_ts"), "published_ts") or 0,`; fail: assert (0 == 1) \| E + where 0 = len([]) \| FAILED tests/test_dividend_evidence.py::test_evidence_pack_missing_time_sequen | `test_evidence_pack_missing_time_sequence_fields_rejected[events/ewy-final.json-published_ts]` |
| 78 | `entropy_arb/cross/dividend_evidence.py:523` | `received_ts=_req_int(data, "received_ts"),` -> `received_ts=_int_strict(data.get("received_ts"), "received_ts") or 0,`; fail: assert (0 == 1) \| E + where 0 = len([]) \| FAILED tests/test_dividend_evidence.py::test_evidence_pack_missing_time_sequen | `test_evidence_pack_missing_time_sequence_fields_rejected[events/ewy-final.json-received_ts]` |
| 79 | `entropy_arb/cross/dividend_evidence.py:524` | `received_seq=_req_int(data, "received_seq"),` -> `received_seq=_int_strict(data.get("received_seq"), "received_seq") or 0,`; fail: assert (0 == 1) \| E + where 0 = len([]) \| FAILED tests/test_dividend_evidence.py::test_evidence_pack_missing_time_sequen | `test_evidence_pack_missing_time_sequence_fields_rejected[events/ewy-final.json-received_seq]` |
| 80 | `entropy_arb/cross/dividend_evidence.py:556` | `received_ts=_req_int(data, "received_ts"),` -> `received_ts=_int_strict(data.get("received_ts"), "received_ts") or 0,`; fail: assert (0 == 1) \| E + where 0 = len([]) \| FAILED tests/test_dividend_evidence.py::test_evidence_pack_missing_time_sequen | `test_evidence_pack_missing_time_sequence_fields_rejected[leg_rules/binance-ewy.yaml-received_ts]` |
| 81 | `entropy_arb/cross/dividend_evidence.py:557` | `received_seq=_req_int(data, "received_seq"),` -> `received_seq=_int_strict(data.get("received_seq"), "received_seq") or 0,`; fail: assert (0 == 1) \| E + where 0 = len([]) \| FAILED tests/test_dividend_evidence.py::test_evidence_pack_missing_time_sequen | `test_evidence_pack_missing_time_sequence_fields_rejected[leg_rules/binance-ewy.yaml-received_seq]` |
| 82 | `entropy_arb/cross/dividend_evidence.py:601` | `received_seq=_req_int(data, "received_seq"))` -> `received_seq=_int_strict(data.get("received_seq"), "received_seq") or 0)`; fail: assert (0 == 1) \| E + where 0 = len([]) \| FAILED tests/test_dividend_evidence.py::test_evidence_pack_missing_time_sequen | `test_evidence_pack_missing_time_sequence_fields_rejected[clocks/binance-ewy.json-received_seq]` |
| 83 | `entropy_arb/cross/dividend_evidence.py:486` | `if key not in data or data.get(key) is None:` -> `if key not in data:`; fail: AssertionError: assert 'published_ts' in 'schema_invalid:AssertionError:' \| E + where 'schema_invalid:AssertionError:' = | `test_evidence_pack_null_time_sequence_fields_rejected[events/ewy-final.json-published_ts]` |
| 84 | `entropy_arb/cross/dividend_evidence.py:952` | `if not applied:` -> `if False:`; fail: assert False \| E + where False = any(<generator object test_evidence_pack_unmatched_special_funding_visible_reason.<loca | `test_evidence_pack_unmatched_special_funding_visible_reason` |
| 85 | `tools/xdividend.py:347` | `if view.unapplied_evidence:` -> `if False:`; fail: assert False \| E + where False = any(<generator object test_cli_unmatched_special_funding_in_sources_and_warn.<locals>.< | `test_cli_unmatched_special_funding_in_sources_and_warn` |
| 86 | `entropy_arb/cross/dividend.py:594` | `health_reasons.extend(f"evidence_unapplied:{r}" for r in view.unapplied_evidence)` -> `pass`; fail: assert False \| E + where False = any(<generator object test_evidence_pack_unmatched_special_funding_visible_reason.<loca | `test_evidence_pack_unmatched_special_funding_visible_reason` |
| 87 | `entropy_arb/cross/dividend_evidence.py:751` | `if size is None or size > max_file_bytes:` -> `if size is None:`; fail: assert False \| E + where False = any(<generator object test_evidence_pack_oversized_record_file_rejected_visible.<locals | `test_evidence_pack_oversized_record_file_rejected_visible` |
| 88 | `entropy_arb/cross/dividend_evidence.py:404` | `if size > max_file_bytes:` -> `if False:`; fail: assert False \| E + where False = any(<generator object test_evidence_pack_oversized_raw_snapshot_rejected.<locals>.<gene | `test_evidence_pack_oversized_raw_snapshot_rejected` |
| 89 | `tools/xdividend.py:618` | `long_fee_bps = (long_spec.taker_fee_bps                                 if long_spec is not None else None)` -> `long_fee_bps = None`; fail: assert None == 2.25 ± 2.3e-06 \| E comparison failed \| E Obtained: None | `test_live_builder_wires_arcus_long_leg_fee_bps` |
| 90 | `tools/xdividend.py:620` | `short_fee_bps = (short_spec.taker_fee_bps                                  if short_spec is not None else None)` -> `short_fee_bps = None`; fail: assert None == 2.25 ± 2.3e-06 \| E comparison failed \| E Obtained: None | `test_live_builder_wires_arcus_short_leg_fee_bps` |
| 91 | `tools/xdividend.py:622` | `margin_inputs = tuple(                     margin_pressure_input_from_spec(spec)                     for spec in (long_spec, short_spec)                     if spec is not None                     and (spec.maintenance_margin_fraction is not None                          or spec.initial_margin_fraction is not None))` -> `margin_inputs = ()`; fail: AssertionError: assert set() == {'arcus.SPY'} \| E Extra items in the right set: \| E 'arcus.SPY' | `test_live_builder_wires_arcus_margin_inputs_unknown_visible` |
| 92 | `tools/xdividend.py:526` | `"taker_fee_bps": spec.taker_fee_bps,` -> `"taker_fee_bps": None,`; fail: assert None == 2.25 ± 2.3e-06 \| E comparison failed \| E Obtained: None | `test_live_builder_wires_arcus_margin_inputs_unknown_visible` |
| 93 | `entropy_arb/cross/dividend_metadata.py:417` | `ref_parts.extend(spec.reasons)` -> `pass`; fail: AssertionError: assert 'binance_status_not_trading' in 'binance:exchangeInfo:EWYUSDT' \| E + where 'binance:exchangeInfo: | `test_binance_exchange_info_non_trading_or_unsupported_contract_rejected` |
| 94 | `entropy_arb/cross/dividend_evidence.py:886` | `a, security_id=fields["security_id"], issuer=fields["issuer"],` -> `a, security_id=None, issuer=fields["issuer"],`; fail: AssertionError: assert None == 'EWY' \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_sets_field[s | `test_security_master_overlay_sets_field[security_id-EWY]` |
| 95 | `entropy_arb/cross/dividend_evidence.py:886` | `a, security_id=fields["security_id"], issuer=fields["issuer"],` -> `a, security_id=fields["security_id"], issuer=None,`; fail: AssertionError: assert None == 'MasterIssuer' \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_set | `test_security_master_overlay_sets_field[issuer-MasterIssuer]` |
| 96 | `entropy_arb/cross/dividend_evidence.py:887` | `share_class=fields["share_class"],` -> `share_class=None,`; fail: AssertionError: assert None == 'master_class' \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_set | `test_security_master_overlay_sets_field[share_class-master_class]` |
| 97 | `entropy_arb/cross/dividend_evidence.py:888` | `leverage_direction=fields["leverage_direction"],` -> `leverage_direction=None,`; fail: AssertionError: assert None == 'LONG' \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_sets_field[ | `test_security_master_overlay_sets_field[leverage_direction-LONG]` |
| 98 | `entropy_arb/cross/dividend_evidence.py:889` | `leverage_multiple=fields["leverage_multiple"],` -> `leverage_multiple=None,`; fail: assert None == 2.5 \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_sets_field[leverage_multiple-2 | `test_security_master_overlay_sets_field[leverage_multiple-2.5]` |
| 99 | `entropy_arb/cross/dividend_evidence.py:890` | `split_version=fields["split_version"],` -> `split_version=None,`; fail: AssertionError: assert None == 'm-v9' \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_sets_field[ | `test_security_master_overlay_sets_field[split_version-m-v9]` |
| 100 | `entropy_arb/cross/dividend_evidence.py:893` | `evidence_expires_ts=fields["evidence_expires_ts"],` -> `evidence_expires_ts=None,`; fail: assert None == 987654 \| FAILED tests/test_dividend_evidence.py::test_security_master_overlay_sets_field[evidence_expires | `test_security_master_overlay_sets_field[evidence_expires_ts-987654]` |
| 101 | `entropy_arb/cross/dividend_evidence.py:382` | `return None, ["missing_raw_snapshot"]` -> `return None, []`; fail: AssertionError: assert (2 == 1) \| E + where 2 = len((LegClock(event_id='EWY:CASH_DISTRIBUTION:2026Q4', market_id='binanc | `test_evidence_pack_missing_raw_snapshot_or_source_ref_is_rejected` |
| 102 | `entropy_arb/cross/dividend_metadata.py:441` | `maint = spec.mark_price * spec.maintenance_margin_fraction` -> `maint = None`; fail: assert None == 9.39620312 ± 9.4e-06 \| E comparison failed \| E Obtained: None | `test_arcus_margin_pressure_inputs_are_explicit_or_none` |
| 103 | `entropy_arb/cross/dividend_metadata.py:446` | `adverse_move_per_share=None, initial_margin_per_share=init)` -> `adverse_move_per_share=0.0, initial_margin_per_share=init)`; fail: AssertionError: assert 0.0 is None \| E + where 0.0 = MarginPressureInput(market_id='arcus.SPY', maintenance_margin_per_s | `test_live_builder_wires_arcus_margin_inputs_unknown_visible` |

- **验证口径（P1-6，可复现命令）**：在本 worktree 仓库根运行 `scripts/check.sh`（临时把主 checkout 的 `.venv` 链接进来；`logs/` 临时链接时/不链接时各跑一次，提交前两个临时链接均移除）：
  - 无 `logs/`（fresh worktree，`logs/spy-depth.csv` 因 gitignore 缺失）：**1158 passed, 4 skipped**（`tests/test_dividend_cli.py:409` live smoke、`tests/test_maker_ondo.py:293` Ondo sandbox creds、`tests/test_spy_gate.py:21,41` sampled depth not present），19 subtests passed；mypy clean **68 source files**。
  - 有 `logs/spy-depth.csv`（主 checkout 存在该 gitignore 文件；临时 `logs` 软链）：**1160 passed, 2 skipped**（仅 live + Ondo），19 subtests passed；mypy clean **68 source files**。
  - 口径说明：`test_spy_gate.py` 用 `skipif(not exists(logs/spy-depth.csv))`，该文件被 gitignore，主 checkout 有、fresh worktree 无，故 2 条测试的条件跳过随环境变化；可复现命令均为仓库根执行 `scripts/check.sh`，上述数字为本 checkout 实测。
- 未覆盖/残余：HL 最低名义仍无公开来源（实盘 HL 准入 UNKNOWN，测试专用 min_notional 明示）；Arcus EWY 不在 `/v1/markets` 且 corporateActions 400 可见（SPY 200 仅验证 shape）；Binance fundingRate 特殊结算仍只作为 adapter + 证据包输入，未自动挂实时情景（无事件窗口过滤）；保证金 adverse move 无机器来源保持 UNKNOWN；证据大小上限未加 CLI flag（仅 loader 可配；scope fence）；发行方/OCC HTML/PDF parser 与独立事件验证留 08。
