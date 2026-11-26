# 执行图交接

图：`spy-maker-hedge-build`（13 票）。终点：用真实小额资金跑通一次机制验证批次。

## 已关

- 08 合约准入补证（research）：证据在 `assets/admission-backfill-2026-11-15.md`。乘数两端为 1；公司行动机制相反（Arcus 20:05 NY 改数量与开仓价；Lighter delist + 按 mark 结算、时点不预告）；Arcus 股息不付现金；RH 的 SPY 无价格带；funding 端点单位未文档化。剩余 U1、U4–U11 列在票内。
- 2026-11-24 决策图 12（公司行动窗口）已关，门禁实现出新票 13（阻塞于 01、03、05），并加入 07 回放门的前置与故障场景。
- 2026-11-24 09 账户只读核验已关：两所签名就绪；资金未到位（Arcus 0、RH 9.98 USDG）；RH chain ID、活动资格、Arcus 折扣是否适用转 10。

- 2026-11-25 决策图 11（采样）已关：六项定值在 `spy-maker.params.yaml`；06 解锁。

- 2026-11-25 决策图 09（验收规格）已关：规格 `docs/strategies/spy-maker-hedge-spec.md`；决策图全部关闭，01 解锁。

- 2026-11-25 执行票 01–07、13 已关；07 回放门 42/42 项 PASS，参数报告已签字（`assets/replay-gate-2026-11-25.md`）。`unknown_window_sec` 定为 300 s，「结果不明 5 min → L2」已由回放验证。
- 2026-11-26 执行票 11（运维上线准备与 preflight）代码、测试、systemd 部署演练与恢复手册已完成并进入 `ready-for-human`：`spy_runner.py --preflight`、看门狗与 `[monitor]`/`[daily-summary]`、`Core` SPY 告警、`live/config-spy.yaml`、`docs/strategies/spy-maker-ops-runbook.md`、`~/.config/systemd/user/spy-maker.service`（演练后保持 `disabled / inactive`）；待人工完成两所入金 ~$1k/所、调 RH 杠杆 ≥ 5x、`.env` 配 Telegram 凭证及核实 `boost_window`。

## 前沿

- 10（沙盒与最小单）已解锁；开始前先给 Arcus index 0 入金。
- 11（运维上线准备与 preflight）处于 `ready-for-human`：按 `docs/strategies/spy-maker-ops-runbook.md` 补齐资金、杠杆、Telegram 后跑 `--preflight --ping-telegram`。

## 下一步

1. 10（沙盒与最小单）：Arcus testnet 启动流程 + post-only 被拒 + dead-man + 批次退出；
   RH 实盘最小单 IOC、跨一次 funding、平仓，并用实测关闭 U1/U5/U7。
2. 人工完成 11 的上线前四步并合票后，进入 12（机制验证小额实盘）。

范围：只读与代码；10 沙盒、11 人工资金/杠杆/Telegram 收尾、12 机制验证未完成。
