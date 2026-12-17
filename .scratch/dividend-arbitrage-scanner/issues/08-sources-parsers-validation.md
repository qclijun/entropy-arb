# 08 · 发行方 / 公告来源 parser 与独立事件验证

**Status:** todo

Status: ready-for-agent

**Blocked by:** None（07 已完成，fa17eac）

## 背景

[07](07-machine-sources-evidence-pack.md) 解决机器接口与手工证据包；仍缺纯网页/PDF 来源的解析器，以及用后续独立事件对阈值和告警做验证（规格 §6「误报与漏报仅对有独立可核对证据的事件标注」、Testing Decisions）。EWY 仍是时序/算术样例，不能替代独立事件验证。

## 范围

1. **OCC Information Memo parser**
   - 用已归档的 OCC memo HTML/PDF（含日期、编号、特别股息金额、记录日/支付日/除息日）做解析样本；fixture 入 `tests/fixtures/`。
   - 解析失败/字段缺失 → 不产生 FINAL 事件或字段保持 UNKNOWN；不得从标题猜金额。
2. **发行方分配日历 parser**
   - 首发 iShares distribution schedule / capital gains estimates（PDF/网页），样本归档后写 parser；其他发行方按拿到的真实样本逐个补。
   - 预估值与定版值区分状态；发行方定版不等于场所定版（02 语义）。
3. **场所公告 parser（仅限已拿到样本的来源）**
   - Binance 公告（如 EWY 特殊分红资金费公告最终金额更新）→ `LegRule` 证据；没有真实样本的来源不做。
   - 每个 parser 必须带 `source_ref`、`raw_snapshot`（SHA256）和发布时间。
4. **独立事件验证报告**
   - 选 EWY 之外至少一个后续事件（例如 12 月下旬排期，如 SNDQ / PBR / 杠杆批次，若数据可得），用 07 的证据包 + 实时录制（或事后同期同步盘口）运行扫描器，记录：信号提前量、公告接收到重算耗时、各规模有效双腿采样占比、被拒原因、按 02/05 语义的误报/漏报判定。
   - 冻结阈值前先跑：结果写入 `assets/t08-evidence.md`，参数变更须记录旧→新与依据。
   - HL 无 `predictedFundings` 形状的 builder-dex 腿继续留 UNKNOWN；若实测发现可靠接口，单独记录并新增测试。

## 验收清单

- [ ] 至少 OCC + iShares 两个 parser 有真实归档样本与离线测试；异常/截断样本测试。
- [ ] 从归档原始文件 → parser → 证据包 → `xdividend --once` 端到端测试通过（不联网）。
- [ ] 独立事件验证报告（可复现的输入版本、配置摘要、命令与结果、未覆盖项）。
- [ ] 变异证明按 CODING_STANDARDS.md 记录；`scripts/check.sh` 全绿；证据入 `.scratch/dividend-arbitrage-scanner/assets/t08-evidence.md`。

## 不做

- 不自动交易、不改生产门禁/部署；不猜未取得样本的接口结构。
