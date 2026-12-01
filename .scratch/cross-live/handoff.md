# 执行图交接：跨所价差回归实盘执行程序（xlive）

地图：[map.md](map.md)

## 前沿

- `08` done（arcus 一市场一 socket，12-02 00:14 重启 10s 采集器）；`03` 进行中：`live.py` + `xlive.py --paper` 已提交，差 1h 纸面运行结果（12-02 01:57 起）再关票；`07` 仍等 03。`11` done：arcus 安静市场用受限额的应用层 ping/pong 推进 socket 时钟；arcus ws 有按 IP 共享的消息限额，实盘程序须计入（见 03 / 04 票）。
- `09` done：entropy-collect 晚间无积压（p99 < 1s），SNDK 前向检验数据可用。`02`、`10`、`12` done。
- **先决问题**（已定位并修复，见 map Notes「修复第二步」）：10s 采集器 arcus 自 12-02 00:15 起与 1s 单市场 socket 同秒一致，此前的 arcus 配对结论仍存疑。

## 依赖拓扑

`{01, 02, 08} → 03 → 04 → 05 → 06`；`07` 依赖 `01, 03, 08`；`08 → 11`；`09`、`10`、`12` 独立

## 状态总览

- `01` done；其余 todo。前置：`entropy-xcollect-1s.service` 2026-11-30 17:10 起采 ANT 1s 数据；lighter 主网 IOC 时延已实测（见 map Notes）。
- 1s 回测最早 12-02/03 有意义（07 ① 部分可在 01 完成后先跑）。
