# 执行图交接

图：`spy-maker-hedge-build`（13 票）。终点：用真实小额资金跑通一次机制验证批次。

## 已关

- 08 合约准入补证（research）：证据在 `assets/admission-backfill-2026-11-15.md`。乘数两端为 1；公司行动机制相反（Arcus 20:05 NY 改数量与开仓价；Lighter delist + 按 mark 结算、时点不预告）；Arcus 股息不付现金；RH 的 SPY 无价格带。剩余 U2–U4、U6、U8–U11 列在票内与规格 §2。
- 2026-11-24 决策图 12（公司行动窗口）已关，门禁实现出新票 13（阻塞于 01、03、05），并加入 07 回放门的前置与故障场景。
- 2026-11-24 09 账户只读核验已关：两所签名就绪；资金未到位（Arcus 0、RH 9.98 USDG）；RH chain ID、活动资格、Arcus 折扣是否适用转 10。
- 2026-11-25 决策图 11（采样）已关：六项定值在 `spy-maker.params.yaml`；06 解锁。
- 2026-11-25 决策图 09（验收规格）已关：规格 `docs/strategies/spy-maker-hedge-spec.md`；决策图全部关闭，01 解锁。
- 2026-11-25 执行票 01–07、13 已关；07 回放门 42/42 项 PASS，参数报告已签字（`assets/replay-gate-2026-11-25.md`）。`unknown_window_sec` 定为 300 s，「结果不明 5 min → L2」已由回放验证。
- 2026-11-26 执行票 11（运维上线准备与 preflight）代码、测试、systemd 部署演练与恢复手册已完成并进入 `ready-for-human`：`spy_runner.py --preflight`、看门狗与 `[monitor]`/`[daily-summary]`、`Core` SPY 告警、`live/config-spy.yaml`、`docs/strategies/spy-maker-ops-runbook.md`、`~/.config/systemd/user/spy-maker.service`（演练后保持 `disabled / inactive`）；待人工完成两所入金 ~$1k/所、调 RH 杠杆 ≥ 5x、`.env` 配 Telegram 凭证及核实 `boost_window`。
- 2026-11-27 执行票 10（沙盒与最小单上线门）已关（`done`）：实盘 `rh-min`（7/7 PASS，跨 `19:00:00Z` 整点 funding）与 `arcus-min --include-dead-man`（7/7 PASS，`$12 USDG` 主网 index 0 用 `0.008` 最小单跑通四项 + `scheduleCancel`）全部通过，**关闭 U1、U5、U7**，确认 **RH chain ID `466324`** 与 **Arcus 5% 折扣（SPY L0 taker 实收 `213 ppm`）**，记录 RH 积分端点（`/api/v1/livePoints/total`）及 Arcus 无公开积分接口；全量校验绿（Ondo 无改动），证据见 `assets/live-gate-2026-11-27.md`。两所实盘残余已确认归零。

## 前沿

- 11（运维上线准备与 preflight）处于 `ready-for-human`：按 `docs/strategies/spy-maker-ops-runbook.md` 补齐两所 ~$1k 资金、调 RH SPY 杠杆 ≥ 5x、配 Telegram 后跑 `--preflight --ping-telegram`。
- 12（机制验证小额实盘）已解锁上线前三道门（07 回放门、04 契约测试、10 沙盒与最小单门均 `done`），当前仍受 11 人工上线四步（及 `boost_window.verified`）阻塞。

## 下一步

1. 人工完成 11 的上线前四步（两所各存 ~$1,000 USDG、RH SPY 杠杆 ≥ 5x、`.env` 配 `TELEGRAM_*` 跑通 `--preflight --ping-telegram`、核实并填入 `boost_window`），合上 11 票。
2. 进入 12（机制验证小额实盘）：用 `capital.side_usd` 实盘完成至少一个完整批次并产出周报。

范围：01–10、13 已全关；当前只余 11 人工运维收尾与 12 机制验证。
