# 09: 账户侧只读核验（人工）

**What to build:** 用只读凭证或在场操作核实两所账户侧事实，不产生任何订单。

- Arcus：API key 注册与签名字段、子账户模型、抵押资产与 USDG 借贷、当前费率档位、SPY 市场费表是否适用。
- RH：独立 base URL 与 chain ID、账户 index、API key、费率档位与活动资格。
- 余额、保证金模式（cross/isolated）、两所各自的资金准备与划转路径。

**Blocked by:** 无（需要用户授权只读凭证或在场的配合）

**Status:** todo

- [ ] 档位、费率、资格逐项记录（含核实时点）
- [ ] 账户 index 与端点、环境标识核对一致
- [ ] 余额与保证金模式记录，两所互不抵扣
- [ ] 全程未下单、未划转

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
