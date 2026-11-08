# 保活深度采样并复算工作日成交与奖励

Type: task
Label: wayfinder:task
Status: open
Assignee:
Parent: [规划 Ondo 流动性池挂单 × Lighter 对冲策略](../map.md)
Blocked by: 

## Question

为深度采样加保活（参照仓库已有的 systemd 定时/服务做法），确保 2026-11-10 起有完整工作日样本；在有至少一个完整工作日后，运行 `tools/ondo_lp.py fills`（SNDK、DRAM、CRCL，`--stale 10` 和 `--stale 30` 两种口径），补齐工作日奖励列（用工作日竞争深度）与 markout，并记录结果路径与关键数字。

## Context

当前采样进程是手动后台运行（2026-11-08 起），没有保活。本票产出事实，不做「是否在工作日挂单」的决定。

## Comments

- 2026-11-08 20:50 CST（12:50 UTC）保活完成：手动后台进程已停，改为 systemd 用户服务 `ondo-depth-sampler.service`（`~/.config/systemd/user/`，`Restart=always`、`RestartSec=30`，已 enable；用户 linger=yes，注销后也继续运行）。日志用 `journalctl --user -u ondo-depth-sampler` 查看。12:50:43 UTC 一轮写入 20 个市场，确认正常。
- 复算已排期：临时定时器 `ondo-fills-weekday.timer` 在 2026-11-10 00:15 UTC 运行 SNDK/DRAM/CRCL × `--stale 10/30`，输出写入 `logs/ondo-fills-weekday-20261110.txt`。临时单元不会在重启后保留；如果期间重启过，需手动重跑同样的命令。
- 冒烟测试（`--days 1`，周末窗口，仅供参考）：SNDK 周末竞争深度中位 $287,842（122 个样本），$5k/边对应周末奖励约 $46，低于原文档的 $62；周末 markout 在 3/5 bps 时为 −7.75/−10.71 bps，原文档没有给出周末 markout。
- 剩余：11-10 之后读取输出，记录工作日竞争深度、奖励列与 markout 的关键数字，然后 resolve 本票。
