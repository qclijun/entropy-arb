# Arcus / Lighter RH 仓位模式事实核对

时点：2026-11-07 05:14 UTC。只读公开资料；未读取凭据、账户接口、现价或费用，未交易、未改项目/Git。使用 find-docs/Context7；未找到直接模式保证处保持 UNKNOWN。

## 结论边界

- **Arcus：有明确的净翻转行为证据，但没有证明所有账户模式均禁止 hedge mode。** 官方 fills 的 `positionEffect` 枚举包含 OPEN/ADD/CLOSE_LONG/SHORT 以及 `FLIP_LONG_TO_SHORT`、`FLIP_SHORT_TO_LONG`；说明 FLIP 是一个用户订单内原仓关闭并在相反方向重新打开。不能把同市场两份策略批次账直接解读为交易所两份独立仓位。
- **Lighter / RH：独立 long/short hedge mode 的可用性 UNKNOWN。** 当前公开 SDK `AccountPosition` 为 `market_id`、`sign`、`position` 等字段；`DetailedAccount.positions` 为其列表。字段暗示以每市场单方向仓位表示，但数组/schema本身未明确保证每 market 唯一，不能据缺少 positionSide 参数断言“不支持 hedge mode”。
- 两者均未在本轮获得“同一账户同一市场可同时独立持 long 与 short”的官方明确保证；也未获得覆盖全部账户配置的“绝不支持”保证。

## 官方来源逐项

1. https://docs.arcus.xyz/api-reference/public/get-positions
   - Context7 `/websites/arcus_xyz` 当次返回：`size` 为 Signed position quantity，正数 long、负数 short；另有 `side=LONG/SHORT`、`marketId`、`accountIndex`。
   - `accountIndex` 取 0–9，标识订单、仓位、fills、API keys 的账户。
   - 等级：signed仓位和账户字段明确；字段不等价于hedge mode的全局否定。
2. https://docs.arcus.xyz/api-reference/public/get-fills
   - Context7 当次返回 OpenAPI 原文要点：`positionEffect`；FLIP 表示同一 user order 内 closed and reopened on the opposite side；taker aggregated update 是该订单全部 fills 的 net effect。
   - 等级：明确净翻转语义；是否存在可切换 hedge mode 仍 UNKNOWN。
3. https://docs.arcus.xyz/api-reference/account/positions
   - Context7 当次返回：订阅某个 sub-account 的 open perp positions，`accountIndex` 是订阅身份的一部分，可按 market 限定。
   - 等级：子账户作用域明确；这是能力事实，不替用户选择账户隔离方案。
4. https://docs.arcus.xyz/api-reference/exchange/modify-order
   https://docs.arcus.xyz/api-reference/exchange/cancel-order
   - Context7 当次返回 `REDUCE_ONLY_REJECTED` / `REDUCE_ONLY_WOULD_INCREASE`：执行会打开或增加账户仓位而非减少时被拒。
   - reduceOnly 是不可通过改单改变的字段。
   - 等级：不能用reduce-only创建或扩大反向仓明确；超量订单究竟整单拒绝、截量、动态取消的细节未从该段证明，UNKNOWN。
5. https://github.com/elliottech/lighter-python/blob/main/docs/AccountPosition.md
   https://github.com/elliottech/lighter-python/blob/main/docs/DetailedAccount.md
   https://github.com/elliottech/lighter-python/blob/main/docs/Account.md
   - 本轮直接成功取得 raw.githubusercontent.com 对应文件，见 `/tmp/lighter-pos.md`、`/tmp/lighter-fullaccount.md`、`/tmp/lighter-account.md`。
   - 仓位字段为 market_id/sign/position，margin_mode单独存在。Account.account_trading_mode 的已记载值为 Classic=0 / Unified=1；不能把该字段误认为 long/short hedge mode。
   - 等级：字段事实明确；每市场唯一仓位、反向成交净冲减保证、hedge mode支持与否仍 UNKNOWN。
6. https://github.com/elliottech/lighter-python/blob/main/examples/README.md
   - Context7 `/elliottech/lighter-python` 返回：position-tied SL/TP随整个position增减，position sign变化时取消。这与净仓翻转模型一致，但不足以排除另一种可选持仓模式。
7. https://apidocs.lighter.xyz/docs/trading
   - Context7 `/llmstxt/apidocs_lighter_xyz_llms_txt` 当次返回 `reduceOnly = 1` 用于保护既有position，未返回超量截量的规范原文。
8. https://docs.lighter.xyz/trading/order-types-and-matching.md
   https://docs.lighter.xyz/developers/robinhood-chain/overview.md
   - 项目当日已有核查 `.scratch/spy-maker-hedge/research/spy-execution.md` 记录：reduce-only减到零且超量部分取消；RH共享主网transaction format/signer/REST/WS，但独立账户/余额/API key/nonce/account index。
   - **本轮这两页直接获取403，Context7未补出相应原文；上述属于同日既有研究的转述，不冒充本轮成功回源。** RH特定hedge-mode明确保证 UNKNOWN；一般SDK语义对RH适用范围依赖该已有核查。

## 对策略批次的必要区分（推论）

策略批次可各自记录开仓成交、方向、成本、目标及实现盈亏；交易所仓位需要按真实账户+市场独立对账。若实际账户为净仓语义，则+10与-6两笔策略敞口对应净+4，并不自动对应交易所long10和short6两份头寸。账面“关闭某批次”所需订单也可能增加当前净仓或翻转，不能只凭该批次的方向标记reduce-only。reduce-only约束真实账户当前仓位，不识别内部批次归属，也不定义FIFO。独立账户或子账户只作为待评估能力事实，本核查不选方案。

## 交接

目标为澄清策略双方向独立批次与交易所净仓的边界。已完成Arcus仓位、成交翻转和reduce-only公开规范核对，以及Lighter公开SDK仓位模型核对；未改项目、未提交、未访问实际账户。Arcus存在明确净翻转语义，Lighter只有字段暗示，双方同账户同市场是否可选独立long/short模式仍UNKNOWN。官方文档直取403，Arcus由Context7补齐，Lighter RH适用范围与超量减仓细节仅引用同日既有研究，需明确保留证据等级。待办是取得上述模式的官方明确说明或在隔离环境验证；不预设FIFO，也不替用户决定子账户隔离。证据在本文件及下列/tmp原始提取。

原始提取：`/tmp/entropy-ctx-arcus-docs.txt`、`/tmp/entropy-ctx-arcus-reduce.txt`、`/tmp/entropy-ctx-lighter-docs.txt`、`/tmp/entropy-ctx-lighter-reduce.txt`、`/tmp/entropy-ctx-lighter-reduce-precise.txt`。
