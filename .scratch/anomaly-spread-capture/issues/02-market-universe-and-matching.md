# 市场范围与跨所合约匹配规则

Type: grilling
Status: resolved
Blocked by: 01

## Question

六个场所之间哪些挂牌算同一合约、纳入采集？要定：按基础资产 + 乘数 + 结算币种匹配的规则，1000x 面值与改名代币的处理，有歧义时剔除；是否按成交额或深度设门槛来控制订阅数，使其落在 01 测出的连接与限额内；hl 是否纳入。

## Comments

## Answer

2026-12-08 grilling 定案（全部按推荐，Q3 按用户改）：

- **同一合约**：基础资产相同、按面值换算后的乘数一致（`1000X` = 1000×X；OKX `ctVal×ctMult`、Gate `quanto_multiplier`、MEXC `contractSize`）、USDT 结算的线性永续；币本位与 USDC 结算合约不纳入（lighter、hl 本身以 USDC 结算，按 1:1 计并在报告注明风险）。启动时各所价格相对中位数偏离 > 5% 的挂牌剔除（改名、撞代号）。
- **范围**：在 ≥ 2 个场所挂牌的全部纳入，不设成交额 / 深度门槛（Gate↔MEXC 类山寨币配对正是 Zuudot 事件集中处）；采集期间记录数据量，量太大再收窄。
- **Bybit 目录**：REST 经 Clash Verge 的 JA 分组监听端口 `127.0.0.1:7899` 可用（实测 2026-12-08：`/v5/market/instruments-info?category=linear` 200、951 个；`/v5/announcements/index?type=delistings` 共 507 条，可回溯）。直连与 7898 仍是 403 / 断连。ws 照旧直连。注：7899 监听名为 `gologin-jms-c18s4`，只发公共只读请求。
- **TradFi 永续**（Binance TRADIFI_PERPETUAL、lighter 股票类、hl-xyz）：纳入并单独标一类；休市时段的事件在报告里另列，不计入通过标准。
- **hl**：纳入 hl 主盘（复用 `entropy_arb/venue_hl.py`）；hl-xyz 随 TradFi 一起采。

