# 09: 账户侧只读核验（人工）

**What to build:** 用只读凭证或在场操作核实两所账户侧事实，不产生任何订单。

- Arcus：API key 注册与签名字段、子账户模型、抵押资产与 USDG 借贷、当前费率档位、SPY 市场费表是否适用。
- RH：独立 base URL 与 chain ID、账户 index、API key、费率档位与活动资格。
- 余额、保证金模式（cross/isolated）、两所各自的资金准备与划转路径。

**Blocked by:** 无（需要用户授权只读凭证或在场的配合）

**Status:** done

- [x] 档位、费率、资格逐项记录（含核实时点）；活动资格两所都无只读接口，转 10
- [x] 账户 index 与端点、环境标识核对一致；RH chain ID 只读不可验，转 10 首笔签名交易
- [x] 余额与保证金模式记录，两所互不抵扣
- [x] 全程未下单、未划转

## 实现备注

## Comments

- 2026-11-16：凭证已放到仓库外 `~/.config/entropy-arb/spy.env`（600，从仓库 `.env` 复制 ARCUS_* 与 LIGHTER_*；仓库 `.env` 未改动，待清理）。以下核验均未下单、未打印密钥。

**已验证**

- Lighter RH：`.env` 的 `LIGHTER_*` 属于 **RH account 47768**（l1 地址与配置一致），`status=1`，`collateral=9.981`；同一 index 在 Core 是另一个地址（collateral 0.007，status 0），不是同一账户。
- Arcus：testnet 的 `/v1/markets`、`/v1/positions` 均 200（空仓）；说明地址在 testnet 可用。

**阻塞项**

1. **Arcus mainnet 不在访问白名单**：`/v1/positions`、`/v1/account` 对配置地址返回 `403 {"error":"address not on access whitelist"}`；`/v1/apiKeys?address=` 在 mainnet 与 testnet 都返回空列表，说明该地址尚未注册 API key（或列表也受白名单限制）。mainnet 需先申请/开通访问，再注册 Ed25519 key。
2. **RH 只读仓位与费率需签名**：`/api/v1/positions`、`/api/v1/accountLimits` 对无 auth 的请求返回 403/400，需要 API key 签名；这部分等执行图 04（Arcus 适配层）或先写一个最小只读签名脚本再做。
3. **资金未到位**：RH 账户只有 9.981 USDG，与机制验证每侧约 $1,000 的准备相差很远；Arcus 侧余额未知（白名单前读不到）。

**顺带发现的风险**

- `ondo-maker.service` 用 `EnvironmentFile=<repo>/.env`，而 `.env` 的 `LIGHTER_*` 已经换成 RH 账户。若重新 `enable/start`，Ondo（Core + SNDK）会拿 RH 的账户索引用 Core 的 URL，必然失败或错配。恢复 Ondo 前需要把 Core 凭证放回它自己的 env 文件。

- 2026-11-24 06:2x UTC 复核（凭证取自仓库 `.env`，新增 `ARCUS_API_*`、`LIGHTER_MAIN_*`）。只用 GET 与本地计算；未下单、未划转、未打印密钥。11-16 的三个阻塞项里，前两项已解除，资金仍未到位。

**Arcus（mainnet `api.arcus.xyz`）**

| 项 | 结果 |
|---|---|
| 访问白名单 | 已解除：`/v1/positions`、`/v1/rateLimit` 等对配置地址返回 200（11-16 为 403） |
| API key | `entropy-arb`，ACTIVE，绑定 `accountIndex` 0（`allSubaccounts=false`），有效期至 2027-05-14；与 `.env` 的 `ARCUS_API_PUBLIC_KEY` 一致；本地由 `ARCUS_API_PRIVATE_KEY`（32 字节种子）推导的 Ed25519 公钥与之相同 |
| 同地址另一 key | `Arcus Web API - …`（网页端生成，`allSubaccounts=true`）；本策略不用 |
| 子账户 | `.env` 为 index 0；`/v1/account` 返回 404 “no activity yet”，即尚未入金、子账户未生成 |
| 余额 / 划转记录 | 0；`accountTransferUpdates` 0 条；无现货抵押 |
| 费率档位 | `tradingFeeTier.level` 0，`feeDiscountPpm` 50000（5% 折扣，未核实是否作用于 SPY 自定义费表） |
| SPY（市场 23）费表 | `hasCustomSchedule=true`；L0 maker 0 / taker 225 ppm（2.25 bps），与 07 票口径一致；L5 起 maker 返佣（−20 ppm） |
| 保证金模式 | SPY-USD `CROSS`，leverage 50（市场默认，未设置覆盖） |
| 限频 | order 池 cap 20000、cancel 池 cap 40000，当前均为 0 用量 |
| 资金路径 | 链上存入 BridgeVault，结算为 USDG（[deposit-onchain](https://docs.arcus.xyz/guides/deposit-onchain.md)）；内部划转只限同钱包子账户之间 |

**Lighter RH（`api.rh.lighter.xyz`，config chain ID 466324）**

| 项 | 结果 |
|---|---|
| 账户 | index 47768，l1 地址与 `.env` 一致，`account_type` 0，`status` 0（11-16 为 1；字段语义未文档化） |
| API key | key index 已注册，服务端公钥与 `LIGHTER_PUBLIC_KEY` 一致；`SignerClient.check_client()` 通过，`create_auth_token_with_expiry()` 成功 |
| 签名只读 | `accountLimits` 200：`user_tier` standard，maker/taker fee tick 0，`volume_quota_remaining` 1000 |
| SPY（市场 26） | `active`；maker 0 / taker 0；最小 0.01 股或 $10；默认 IMF 50%、最低 2% |
| 余额 / 持仓 | USDG 抵押 9.981，可用 9.981，无持仓、无挂单 |
| chain ID | 只读接口不暴露（`/info` 只返回合约地址）；签名交易才会验证，转 10 |

**结论与转交**

- 两所都已具备签名条件，账户、端点和 key 对应一致；两所保证金各自独立，互不抵扣。
- **资金未到位**：Arcus 0、RH 9.98 USDG；07 票定的机制验证每侧 $2k。10 票的最小单门只需每侧 ≥ $10–20，但要先给 Arcus index 0 入金。
- 转 10：RH chain ID（首笔签名交易）、两所活动/积分资格（无只读接口）、Arcus 5% 折扣是否作用于 SPY 自定义费表（看首笔 taker 成交的实收费）。
- 11-16 提到的 Ondo env 风险已消除：`config.py` 的 `LIGHTER_ENV_KEYS` 已把 Core 映射到 `LIGHTER_MAIN_*`、RH 映射到 `LIGHTER_*`。`~/.config/entropy-arb/spy.env` 是 11-16 的旧副本，现在没用了，可以删。
