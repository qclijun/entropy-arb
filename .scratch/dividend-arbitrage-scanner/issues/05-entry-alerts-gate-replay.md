# 05 · 统一只读入口、告警、独立禁开输出与回放一致

**Status:** done

Status: ready-for-agent

**Blocked by:** 03, 04

## 规格

[完整规范](../../../docs/strategies/dividend-arbitrage-scanner-spec.md) §1、§3.3、§6、Testing Decisions 统一验收入口。验收 T09、T10、T11。

## 交付目标

- 统一只读入口：同一入口吃可控时钟推进的事件版本、规则、交易状态、盘口、汇率、资金费（实时与回放共用，相同时间戳以持久化接收序号定序）；输出事件/录制名单、逐方向逐规模评分、告警变化、禁开判断、数据健康；每条带事件与修订 ID、原生合约 ID、评估时间、配置版本、来源引用、证据等级、原因。只读：不下单、不改仓、不写生产配置、不控制服务（T10 全流程断言）。
- 机会名单与告警：金额/规则待核保留待复核观察；假设成立的单列条件候选；证据完整+符合入场限制+净收益条件才发正式告警；预估阶段单列情景提示，定版后独立重确认。每 10 秒评分（可配置），基准净收益率 ≥2.5% 且组合压力净收益 >0，连续 3 个有效采样才升级定版机会（3% 为独立比较档）；连续性以事件版本×配对×方向×规模为单位，跳拍/旧报价/版本切换/任一失败重置；第三拍恰在截止禁止升级（T09）。公告修订、取消、只减仓、过期、停牌、深度失效立即撤销（风险提示不等待连续确认）；重复输入/重连/重放不重复报警；重启无法恢复连续证据时重新确认。排序：先证据等级分组，同规模内按压力净收益率、基准净收益率、剩余时间；完整保留未通过原因。
- 独立禁开输出：事件名单逐标的窗口供其他策略门禁消费（沿用现有策略对日历缺失/过期/持仓的处理）；输出适用策略、禁开区间、原因与证据；与分红研究评分分别报告；首版仅验证输出与模拟消费，不改生产配置（T10）。
- 回放一致与降级：逐时比较在线模拟与离线回放，名单/原因/现金流/告警一致（T11）；删任一腿历史深度只许降级估算+覆盖缺口，禁止可成交结论；缺数据不计零机会；报告提前量、接收到重算/告警耗时、各规模有效双腿采样占比、被拒原因与无法判断时段；误报/漏报仅对有独立可核对证据的事件标注。
- 收尾证据：运行配置、输入版本、测试结果与未覆盖项存本图 `assets/`，区分历史代理估算与独立事件验证（EWY 仅时序+算术样例，无同期币安双腿完整盘口）。

## 验收清单

- [ ] T09、T10、T11 场景测试全绿；与 02–04 合计覆盖 T01–T11。
- [ ] 变异证明记录在案；`scripts/check.sh` 通过。
- [ ] 证据写入 `.scratch/dividend-arbitrage-scanner/assets/`（gitignore，入库需 `git add -f`）。

## Answer

新增 `entropy_arb/cross/dividend.py`：纯函数 `evaluate(now_ts, view, cfg)`（统一只读入口；`DividendView` 的 seq 类输入在任何腿拼接前先按 `received_seq <= cursor` 过滤，准入/时钟为调用方快照并由自身过期时间把关；输出事件名单、录制计划引用、逐方向逐档 `PairScore`（消费 03 截止 + 04 容量/现金流/压力）、数据健康、逐标的 `NoOpenWindow` 禁开窗口（无配对事件也发；未改 `maker/corporate.py`、`cross/gate.py` 与任何生产配置，兼容性只由测试模拟消费证明））、`AlertTracker`（连续性键=事件×修订×配对/方向×规模，另以规则/情景 seq 指纹感知规则变更；10s 节拍可配、3 个连续有效样本升级 `FINAL_OPPORTUNITY`、基准 ≥2.5% 且组合压力 >0（`min_stress_per_share`）；跳拍/重复旧报价/版本或指纹变更/任一失败重置；第三拍恰在有效截止禁止升级；ESTIMATE 阶段提示单列且每键只发一次；修订/取消/过期/停牌/深度失效立即 `INVALIDATED`（含告警键消失）；同 `(now_ts, cursor)` 重复投递幂等；重启靠显式 `AlertTracker.snapshot/from_snapshot` 恢复，无快照则从零重新确认；排序=证据等级组→规模→压力收益率→基准收益率→剩余秒数，失败原因全保留）、`evaluate_with_alerts`、`replay` 回放驱动与 `replay_report`（逐档有效采样占比、被拒原因、提前量、无法判断时段；删任一腿深度只出降级估算+覆盖缺口）。`DividendConfig` 新增 `alert_cadence_sec`、`alert_confirm_samples`、`safety_margin_sec`、`min_stress_per_share`（digest 随之变更，已记录于证据文件）。模块已加入 `scripts/check.sh` mypy 枚举（64 files）与 `cross/__init__.py` 文档行。

### 变异证明（CODING_STANDARDS.md）

每项改一行、跑对应测试确认红、还原后全绿（16 passed）。细节与行号见 `assets/t05-evidence.md`：

| 变异 | 位置 | 红的断言 |
|---|---|---|
| 跳拍间隔门 `> cadence` 改 `> 10**9` | dividend.py:664 | T09 skipped beat 告警时刻错误 |
| 重复旧报价等值判断 `==` 改 `!=` | dividend.py:651 | T09 duplicate old quote |
| 规则指纹重置禁用 | dividend.py:638 | T09 rule change |
| 报价 cursor 过滤删除 | dividend.py:208 | T11 future quote 被选中 |
| 截止 blocker + eligible 截止条款删除 | dividend.py:411,475 | T09 third-at-deadline |
| 缺现金流 `degraded=True` 改 False | dividend.py:470 | T11 missing leg degraded |
| 无配对门禁 reason 改名 | dividend.py:321 | T10 no-pair gate |
| 确认门槛 3 改 1 | dividend.py:670 | T09 three-valid-once |
| 重复投递幂等禁用 | dividend.py:613 | T09 duplicate delivery |
| `EvaluationResult` 改 unfrozen | dividend.py:182 | T10 data-only |
| ESTIMATE 阶段强制 FINAL | dividend.py:274 | T10 estimate observable |

注：修订 cursor 过滤为三层（`_visible_revisions` + `event_list`/`merge_events` 的 `up_to_seq`），单删一层不泄漏（纵深防御本身）；报价路径单点变异已证可红。

### 验证

- `tests/test_dividend_entry.py`（T09/T10/T11，16 tests）：16 passed；与 02–04 合计覆盖 T01–T11。
- `scripts/check.sh`：958 passed / 3 skipped / 19 subtests，mypy 64 files clean。worktree 需临时 symlink 主仓 `.venv` 与 `.scratch/ondo-lp-maker-build/assets`（`reward` 模块主仓独有）才能全量收集，验证后已移除、不入提交。
- 证据：`.scratch/dividend-arbitrage-scanner/assets/t05-evidence.md`（含运行配置 digest/阈值、输入夹具版本、未覆盖项：实时 feed 适配器未实现、独立事件验证待后续、EWY 仅时序+算术样例）。
