# 01: 贯穿路径：回放数据 + 账本 + 单侧 SPY 挂单

**What to build:** 一条贯穿执行核心全部层的最细路径：用只读采样/公开成交回放模拟场所，SPY 策略只挂一侧 post-only 单，成交经账本入账，批次与库存可导出。模块边界依据[决定执行核心契约扩展与交易批次视图](../spy-maker-hedge/issues/08-decide-module-seams.md)，数量与去重依据[决定分笔对冲与异常恢复状态模型](../spy-maker-hedge/issues/06-decide-fill-hedge-recovery.md)。

- `strategy_spy.py` 最小版：`decide(snapshot)` 纯函数，只输出一侧（Arcus 买一）的期望挂单。
- 账本：先写意图再发送；`fill_id = orderId:tradeId` 去重；事件带批次标识与首笔成交时间。
- 订单链：撤单 → 等终态 → 按「批次目标量 − 链上已成交」重挂，不补单，测试断言。
- 回放输入用 `tools/spy_depth_sampler.py sample` 的 CSV 与公开成交；模拟场所由分档深度合成盘口。
- 配置沿用严格 schema；运行元数据（配置 hash、代码 commit）写入账本。
- 不新增协议基类，不复制核心。

**Blocked by:** 09（决策图：验证门槛与最终规格结构）

**Status:** todo

- [ ] 回放至少 1 小时样本并正常结束
- [ ] 每笔发单前都有意图事件；重复与乱序成交只入账一次
- [ ] 账本推导库存与模拟场所持仓逐时刻一致
- [ ] 撤单重挂量 = 目标量 − 已成交量（测试断言）
- [ ] `decide` 无 I/O、可单测

## 实现备注
