# EWY 型跨场所分红套利扫描器

## Notes

本图为本地执行图。正式规格与工单分开维护，交易口径以[规格正文](../../docs/strategies/dividend-arbitrage-scanner-spec.md)为准。工单记录完成度与验收证据。

- 本地研究材料（另存） · 设计稿 `docs/research/dividend-arbitrage-scanner-design-2026-12-16.md` · EWY 复盘 `docs/research/ewy-dividend-arbitrage-20261215.md` · 排期样例 `docs/research/tradfi-perp-dividend-watch-2026-12-15.md`
- 本地审核证据（另存） · 独立审核 `.scratch/dividend-scanner-review/assets/review.md` · 样本及输入哈希 `.scratch/dividend-scanner-review/assets/results.txt` · 复核脚本 `.scratch/dividend-scanner-review/assets/check.py`
- [领域术语](../../GLOSSARY.md) · [ADR 0001](../../docs/adr/0001-cross-spread-viz-architecture.md)

## Tickets

- [01 · EWY 型分红套利扫描器规格与验收](issues/01-dividend-arbitrage-scanner.md)

## Decisions so far

- 2026-12-16 用户确认实时与回放用统一只读入口验收。以相同事件版本、规则、盘口和资金费核对录制名单、评分、告警和禁开结果。
- 日历、录制、机会资格分开。每腿独立维护规则与时间，按同底层数量计算完整往返净收益。EWY 仅验证时序、单腿深度与算术。
- [01](issues/01-dividend-arbitrage-scanner.md)
- [02](issues/02-event-rules-admission.md) · [03](issues/03-leg-clocks-recording.md) · [04](issues/04-capacity-cashflows.md) · [05](issues/05-entry-alerts-gate-replay.md) · [06](issues/06-xdividend-cli-adapters.md) · [07](issues/07-machine-sources-evidence-pack.md) · [08](issues/08-sources-parsers-validation.md) 已发布规格，执行待办。后续证据放入本图 assets 目录。
- 2026-12-16 已拆子票链 02→03→04→05（01 为伞票）。[02](issues/02-event-rules-admission.md) 完成并合入 `feat/dividend-arbitrage-scanner`（dd617b5）：`dividend_events.py` 事件追加版本/多源去重/逐腿规则/合约准入，T01–T03 共 21 测试 + 10 项变异证明，check.sh 898 全绿。
- 2026-12-16 [03](issues/03-leg-clocks-recording.md) 完成并合入集成分支（ee637d3）：`dividend_recording.py` 逐腿时钟/区间左闭右开、有效截止（双腿交集减余量）、72h 预录计划与版本交接（首次有效双边报价才确认），T04/T05 共 15 测试 + 11 项变异证明，check.sh 913 全绿。
- 2026-12-16 [04](issues/04-capacity-cashflows.md) 完成并合入集成分支（00a4506）：`dividend_books.py` 分档容量（HL 快档确认/慢档降级、触带只标风险）+ `dividend_funding.py` 往返现金流与压力情景，T06–T08 共 31 测试（T07=3.95170±1e-5）+ 12 项变异证明，check.sh 944 全绿。
- 2026-12-16 [05](issues/05-entry-alerts-gate-replay.md) 完成并合入集成分支（d7ef7a3）：统一只读入口 `evaluate()`、告警连续性状态机、独立禁开输出、回放一致，T09–T11 共 16 测试；证据存 `assets/t05-evidence.md`。
- 2026-12-16 双轴 code-review 后修复并合入（c0cf993，1025 测试全绿）：HL 慢深确认上限、延迟解锁压力必现、补偿逐组成过规则、received_seq 全覆盖、人工摘要与录制计划序列化、60 项变异证明回填。伞票 [01](issues/01-dividend-arbitrage-scanner.md) 关闭。实盘 feed/部署与独立事件验证仍按 out-of-scope/未验证记录，未假装完成。
- 2026-12-16 用户确认开 [06](issues/06-xdividend-cli-adapters.md)：`tools/xdividend.py` 薄 CLI + 数据源适配器，做成可挂跑的只读监控（仍不下单、不改生产门禁、不启停服务）。
- 2026-12-16 [06](issues/06-xdividend-cli-adapters.md) 完成：`tools/xdividend.py` 薄 CLI + `dividend_sources.py` 适配器（HL/Binance 预估资金费实盘样本核验、Arcus 事件 fixture、发行方/场所公告 UNKNOWN 回退），systemd 单元仅文件；双轴审查后修复默认路径缺腿健康、tick builder 接线、settlement 未知不伪造、poller 配置化、51 项变异证明回填。证据 `assets/t06-evidence.md`。实盘准入/时钟/费用假设仍 UNKNOWN（需来源样本），不假装可评分。
- 2026-12-16 用户确认开 [07](issues/07-machine-sources-evidence-pack.md)（机器元数据 adapter + 人工核验证据包）→ 08（发行方/公告 parser + 独立事件验证）。已实测公开接口：Binance exchangeInfo/premiumIndex/fundingRate（含 `rateType` Special/Regular）、HL metaAndAssetCtxs（io dex）、Arcus markets/corporateActions；金额与公告原文仍需样本归档，不猜。
- 2026-12-16 [07](issues/07-machine-sources-evidence-pack.md) 完成并合入集成分支（fa17eac）：`dividend_metadata.py`（Binance exchangeInfo/fundingRate、HL metaAndAssetCtxs、Arcus markets/corporateActions）与 `dividend_evidence.py`（security_master/fee_profile 配置、`--evidence-dir` 证据包 SHA/大小/schema 校验、未应用记录可见），CLI 新旗标与 EWY 样例端到端；双轴审查后修复 listing 门被 security-master 覆盖、时间/序号缺省 0、未匹配特殊流水静默丢弃、Arcus 费用/保证金接线，变异证明回填至 103 行。证据 `assets/t07-evidence.md`。仍未覆盖：HL min_notional 未公开（准入保持 UNKNOWN）、Arcus 无 EWY 市场、发行方/OCC parser 与独立事件验证归 08。

## Not yet specified

各来源的实际抓取频率、可用额度、延迟预算、压力幅度与正式告警阈值需在独立事件验证前配置并冻结。不得把研究参数当作实盘设置。

## Out of scope

自动交易、生产部署、改动运行中的采集服务、现货执行及账户税务认定。
