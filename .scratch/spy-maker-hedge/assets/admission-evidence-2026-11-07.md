# SPY 准入事实复核（只读）

日期：2026-11-07。未连接账户、钱包、下单、联系第三方或修改仓库。仅输出 /tmp 证据。事实与政策选择分离。

## 证据矩阵

|事项|级别|当前证据与边界|
|---|---|---|
|Arcus 身份与报价|已确认|公共 /v1/markets 的 marketId=23，SPY-USD，PERPETUAL，baseAsset=SPY，quoteAsset=USD；报价单位 USD 不等于结算币 USDG。 [A1]|
|RH 身份|已确认|公共 orderBookDetails 的 market_id=26，symbol=SPY，market_type=perp；不使用 spot2065 的乘数。 [R1]|
|Arcus 经济乘数、1单位对应1股PnL|UNKNOWN|目录 baseAsset/stepSize/assetResolution 不足以证明经济PnL乘数；价格页确认 mark 为PnL估值参考，但未给数量×价格差的完整带单位合约定义。 [A1], [A3]|
|RH 经济乘数|仅字段值|perp26 multiplier=1.000000000000000000、quote_multiplier=1；base_asset_id=quote_asset_id=0；这些不是‘1单位=1股’公司行动后仍成立的证明。size_decimals=4 是编码精度。 [R1]|
|双方抵押|已确认|Arcus RWA页：USDG collateral；Lighter官方RH差异页：Main collateral USDG（6 decimals）；Robinhood域官方页确认assetIndex3及1USDG=1e6。 [A2], [D1], [D2]|
|双方SPY最终PnL/资金费入账币种|UNKNOWN|抵押USDG已确认，不据此补写合约级结算币约束；RH perp的quote_asset_id=0不自动映射USDG。 [A1], [R1], [D1]|
|Arcus公司行动|已确认机制；细节UNKNOWN|RWA官方页明确股息、拆股反映到oracle price；不是通过funding支付。未给逐事件公式、日期、持仓数量是否重标、SPY完整调整feed身份；不能据此保证两端经济数量等价。 [A2]|
|RH公司行动|UNKNOWN|本轮公开材料未找到perp26的股息/拆股处理规则；不能拿RH stock-token或spot2065规则代替。 [R1], [D1]|
|Arcus 24/7与RTH|已确认|官方RWA页：24/7，overnight/weekends/holidays可调整仓位；04–20ET为RTH窗口（含盘前盘后），不是perp开放交易时间边界。API实采ONLINE、isOutsideRth=true。 [A1], [A2]|
|Arcus盘外oracle/anchor|已确认|价格页：盘外mark来自订单簿、没有oracle clamp但受bands约束；盘外oracle由内部mark派生。RWA页：anchor为离开RTH时5分钟mark EWMA；正常周五20ET anchor贯穿周末，无周末重封。该休市价格带机制不设 halt state，带内交易不受限、边界执行拒绝；这不替代单独核对市场 ONLINE/OFFLINE。anchor/外部feed静止不能单独证明perp市场关闭。 [A2], [A3]|
|RH交易时段/停牌|仅字段值＋UNKNOWN|perp26 status=active、is_frozen=false、market_config.trading_hours=""、force_reduce_only=false。空字段不能证明24/7，也不能证明无休市/停牌；RWA交易日历和盘外机制仍UNKNOWN。 [R1]|
|RH盘外oracle|UNKNOWN|不能把主站默认规则直接当perp26盘外fallback证据。 [R1], [D1]|
|Lighter资金费的一般机制|已确认文档适用范围|官方RH差异页明确same REST API/WS/transaction format，“everything in these docs applies”，仅差异另列。资金费概念页：每小时整点，premium按1小时TWAP，/8，payment=-position×index×fundingRate。该继承说明可支持通用机制，不能填补RH市场特定oracle/时段空白。 [D1], [D3]|
|RH funding字段与单位|部分确认；编码/端点周期UNKNOWN|perp26 raw funding_premium_multiplier=50、funding_clamp_small="0.0500"、big="4.0000"、base_interest_rate="0.0032"。概念页明确很多RWA的base interest为0.0032%，且FundingPremiumMultiplier语义范围(0,1]、RWA为1/2。说明API raw50与语义0.5不能混作无量纲值；当前未直接核实其编码scale。funding-rates端点实采exchange=lighter、rate=0.000032；官方参考仅称rate value，不能因数值吻合就指定它是hourly、8h、APR或百分数。实时应看market_stats。 [R1], [R3], [D3], [D4]|

## 当前官方来源

- https://api.arcus.xyz/v1/markets
- https://docs.arcus.xyz/concepts/perpetuals/real-world-assets.md
- https://docs.arcus.xyz/concepts/perpetuals/prices.md
- https://docs.arcus.xyz/concepts/perpetuals/overview.md
- https://api.rh.lighter.xyz/api/v1/orderBookDetails
- https://api.rh.lighter.xyz/api/v1/assetDetails
- https://api.rh.lighter.xyz/api/v1/funding-rates
- https://docs.robinhood.com/chain/lighter-domains/
- https://apidocs.lighter.xyz/docs/lighter-rh （Context7官方文档索引实时返回；直连403）
- https://docs.lighter.xyz/trading/funding.md
- https://apidocs.lighter.xyz/reference/funding-rates （Context7官方文档索引实时返回）

## 证据文件与访问边界

/tmp/spy-facts-arcus_markets.txt、rh_markets.txt、rh_funding.txt、rh_assets.txt 为公开API原文；同前缀 arcus_rwa_md.txt、arcus_prices_md.txt、arcus_overview_md.txt、lighter_funding_md.txt 为官方Markdown。普通Arcus文档页403，但加.md并以常见User-Agent公开请求成功；未使用认证。Context7无MCP工具，已按find-docs先library再docs使用ctx7 CLI官方索引。未找到特定事实不代表官方绝无相关规则。

阶段交接：目标是给[决定合约准入证据与未知项处理](../issues/10-decide-contract-admission.md)补充合约准入证据，消除可公开核验的旧UNKNOWN，同时保留不能证明的项。本轮未提交、未推送、未修改仓库；用官方公开API重新确认Arcus23与RH26及raw字段，官方Markdown新确认Arcus股息拆股进oracle、盘外24/7和anchor/band机制；Lighter文档确认RH通用API继承及小时资金费机制，但端点费率周期、raw50编码、经济PnL乘数、最终结算币及RH盘外日历/oracle仍缺直接证据。待办是父agent将矩阵用于用户三项准入政策讨论；事实核对不代选阈值或豁免，证据均在本文件与同前缀原文。

## 本次原文指纹

以下是本机公开采样文件的 SHA-256，用于区分本轮证据；文件落盘时间不等同于交易所事件时间。原文仅保留于 /tmp，版本化的矩阵是摘述，不是完整的协议语义证明。

- `spy-facts-arcus_markets.txt`: `21355bb526f023d74b91d3074d78429e90840721a3bf5d816a690858f7391311`
- `spy-facts-rh_markets.txt`: `e8e56a76fd8eb5ce77c1bef03c937049a82bb7cc61b3a4f38453447f06b9028b`
- `spy-facts-rh_funding.txt`: `1eba4578f198e7fbe1f437291314a85c322305968fd48a0d3c8b502697133cea`
- `spy-facts-rh_assets.txt`: `5c0f12b48d1964be35ebfb41ba3b024e3896199f8e1a406e73280d1a55ebfc2d`
- `spy-facts-arcus_rwa_md.txt`: `756b1ace8e6d7ae22313ca40e540c0383693dcd4961609ad088ea9cac268ee7f`
- `spy-facts-arcus_prices_md.txt`: `fddfcda1a099e4d101a1b54209f90d4cddc2f28f2b88f60813f0e0653560ec2e`
- `spy-facts-arcus_overview_md.txt`: `cadfb08e7596224372becb09e3eeb8fc1cd4d1383e70e1309dc41e05d61212a4`
- `spy-facts-lighter_funding_md.txt`: `19d8250454f4ac429146dc39e64b174f4e9a5e5afab75a6aa791ca3cc15b889c`

## 来源索引

[A1]: https://api.arcus.xyz/v1/markets
[A2]: https://docs.arcus.xyz/concepts/perpetuals/real-world-assets.md
[A3]: https://docs.arcus.xyz/concepts/perpetuals/prices.md
[R1]: https://api.rh.lighter.xyz/api/v1/orderBookDetails
[R3]: https://api.rh.lighter.xyz/api/v1/funding-rates
[D1]: https://apidocs.lighter.xyz/docs/lighter-rh
[D2]: https://docs.robinhood.com/chain/lighter-domains/
[D3]: https://docs.lighter.xyz/trading/funding.md
[D4]: https://apidocs.lighter.xyz/reference/funding-rates
