# 02 · 事件名单、规则版本与合约准入（领域核心）

**Status:** done

Status: done

**Blocked by:** None

## 规格

[完整规范](../../../docs/strategies/dividend-arbitrage-scanner-spec.md) §2、§3.1、§4 首条。验收 T01、T02、T03。基线为集成分支 `feat/dividend-arbitrage-scanner`。

## 交付目标

可推进的纯领域层（实时与回放共用）：

- 事件归并：证券稳定标识 + 公司行动类型 + 分配批次归并多源公告，同批次普通股息/短期/长期资本利得组成独立存值；同日不同批次分开；日期变更保留原事件关联。
- 版本追加：修订只追加不覆盖（预估→定版→下修→取消/明确零），带发布时间、首次接收时间、生效区间、核验时间、来源引用；金额未知（TBD）显式为 UNKNOWN，禁止当零；发行方定版不自动等于场所定版。任意时刻评估只读截至当时可见的版本（防未来信息泄漏）。
- 逐腿规则：按事件×场所×原生合约核实补偿（全额/部分/明确不补/未知）；只有明确不补计零；过期先验、价格推断、缺资格快照/排除名单核验均不足以确认。预估下限 2% 仅提优先级，不决定事件名单去留（低分配/无配对/零值仍在名单并可触发门禁，T01）。
- 合约准入：证券标识、发行方、份额类别、杠杆方向与倍数、拆股生效版本、原生合约、经济乘数确认同一敞口；ticker 相同或价格接近不足以通过（T03）。
- 输出：事件名单记录（携带事件与修订 ID、原生合约 ID、评估时间、配置版本、来源引用、证据等级、原因；缺值显式 UNKNOWN）。本票不做录制交接、时钟、评分——那是 03/04 的输入契约，接口在票内写清并供其消费。

## 验收清单

- [x] T01、T02、T03 场景测试全绿（见规格 Testing Decisions 表）。
- [x] 变异证明：按 CODING_STANDARDS.md，对关键断言各打红一次并记录在案。
- [x] `scripts/check.sh` 通过；新增模块进 mypy 范围（如需改 check.sh 写明）。

## Answer

交付 `entropy_arb/cross/dividend_events.py`（纯领域层，无时钟/录制/评分）：
`ComponentAmount`/`EventRevision`（追加式修订输入）→ `visible_revisions`（按
`received_ts`/`received_seq` 可见性过滤）→ `merge_events`（按证券+行动类型+批次
归并、同批次各组成独立存值、按 (组成, scope) 取最新可见版本、多源同值只计一次
但累积 `source_refs`；同日不同批次分开、日期变更保留 `event_id` 并留 `ex_dates`
历史）→ `event_list`（事件名单记录，见下）。逐腿：`LegRule` +
`leg_amount`/`net_compensation`（只有 EXPLICIT_NONE 计零；过期证据、先验/价格
推断、缺资格快照（`eligibility_snapshot_ts` 为空亦拒绝）或缺排除名单核验均
UNKNOWN）。合约准入：`AdmissionEvidence`/`admit_pair`（证券/发行方/份额类别/
杠杆方向与倍数/拆股版本必一致且已知，经济乘数、数量步长、最低名义额必须已知，
证据过期或未核验拒绝；ticker/价格不参与判定），`admission_from_market` 从
`Market`（含既有 `ct`）构造证据。`DividendConfig` 为冻结 dataclass，`version`
为规范 JSON 的 sha256 摘要（maker 先例），盖在每条名单记录上。

供 03–05 消费的接口：`EventRevision`/`ComponentAmount`（输入）、`DividendEvent`/
`ComponentState`（归并快照）、`EventListRecord`（携带事件与修订 ID、原生合约 ID、
评估时刻/序号、配置版本、来源引用、证据等级、原因；缺值显式 None+原因）、
`LegRule`/`AmountResult`/`net_compensation`、`AdmissionEvidence`/`admit_pair`、
`NoOpenWindow`（仅类型，窗口构建属 05）、`DividendConfig`。记录上的
`gate_applicable`/`prev_trading_day`（复用 maker `prev_trading_day`，未复用
`dividend_window` 语义）供 05 门禁消费；TBD/低分配/零值/无配对均在名单内，
2% 预估下限仅置 `priority_recording`（TBD 且特别分配/人工关注/资本利得组成时
亦优先），取消事件保留在名单但 `gate_applicable=False`。后续模块名按探索笔记
§c 保留：`dividend_books.py`/`dividend_funding.py`/`dividend.py`/
`dividend_recording.py`（本票未建）。

规格歧义的裁决：(1) 分配率基数按组成取值，优先 FINAL 点额、否则预估下限，
发行方与场所两个 scope 不相加（防重复计入）；(2) 合约准入要求步长/最低名义额
已知（§4 对齐所需证据），乘数数值对齐留给 04 容量层；(3) 期望金额的下修通过
追加新修订表达，旧版本在旧游标下不变。

### 变异证明（CODING_STANDARDS.md）

每项改一行、跑对应测试确认红、还原后全绿（21 passed）。文件均为
`entropy_arb/cross/dividend_events.py`：

| 变异 | 位置 | 红的断言 |
|---|---|---|
| 去掉 `received_ts <= as_of_ts` 过滤 | :196 | T02 `at150.amount_low == 1.0`（得 0.5，未来下修泄漏） |
| 状态键加 `source_ref`（三源各一份） | :259 | T02 `len(components) == 1` |
| venue 状态并入 issuer scope | :259 | T02 `by_scope["ISSUER"].status == "FINAL"` |
| 过期证据检查改为 `if False` | :345 | T03 `out.known is False` |
| UNKNOWN 补偿返回 0.0 已知 | :356 | T03 `out2.amount is None` |
| UNKNOWN 金额返回 0.0 已知 | :358 | T03 `out.amount is None`（`amount_unknown`） |
| PARTIAL 按全额付 | :363 | T03 `out.amount == 1.0` |
| 删除杠杆方向/倍数检查 | :449–452 | T03 `any("leverage" in r ...)` |
| `observation_only` 恒 False | :598 | T01 TBD 记录 `observation_only is True` |
| `gate_applicable` 额外要求 priority | :613 | T01 低分配记录 `gate_applicable is True` |

### 验证

- `tests/test_dividend_events.py`：21 tests（T01 六个分支/名单场景、T02 五个、
  T03 十个），全绿。
- `scripts/check.sh`：全量 896 passed / 3 skipped，mypy 60 files clean
  （含新增的 `entropy_arb/cross/dividend_events.py`，已加进 mypy 枚举）。
