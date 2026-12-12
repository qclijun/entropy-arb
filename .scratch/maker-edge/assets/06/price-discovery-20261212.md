# 价格发现首测（06 票，探索性，未关票），2026-12-12

复现：`.venv/bin/python tools/price_discovery.py`（默认 srv 时钟）；时钟敏感性：`.venv/bin/python tools/price_discovery.py --clock recv`。明细 `discovery-20261212.json` / `discovery-recvclock-20261212.json`（同目录）。数据日期默认 2026-12-10（部分日，起点 15:47 ET）与 2026-12-11（首个完整 UTC 日），根目录 `logs/ticks-ant-vps/`。依赖 numpy（仅 `requirements-dev.txt`，离线研究用）。

口径：

- 时段按 ET 切分：盘中 = 美股正式 RTH 09:30–16:00；盘外 = 04:00–20:00 ET 中正式 RTH 之外（20:00–04:00 过夜段不在本票范围）。完整正式盘只有 12-11 一天（12-10 仅尾部 13 分钟）。
- 对齐默认用两所 `srv_ms`（场内时钟），并以 `recv_ms`（本机接收时刻）复跑 HY 做敏感性。oracle 用 `oracleEpoch`（Pyth 发布微秒；缺失时回退 `epoch` 纳秒）。
- HY：10ms 等宽 bin 增量的同步互相关（分箱后 HY 重叠和化为 lagged bin 乘积和，FFT 全 lag），是 HY 的分箱近似而非异步重叠估计器；正 lag = 第二序列领先 arcus。10ms 全曲线见 JSON `curve`。
- IS：1s 网格双变 VECM（协整 (1,−1) 强加，1 阶滞后），回归行按连续窗口生成后堆叠（不跨窗口差分），Hasbrouck 上下界。
- 预测回归：100ms 网格采样，目标 arcus 中价在 100ms/1s/5s 的 log 变化；基础 = microprice 偏离 + 过去 1s OFI（BBO 顶档算 Cont OFI，美元化）；增量分别测 oracle 偏离（log oracle − log arcus 中价，P2b 的「标的」以已录的 oraclePrices/Pyth 为代理——tickrec 未录独立现货报价，这是本测的范围限制）与 lighter 基差偏离（扣 60s EMA；此为 h1 的 k 特征诊断，不是 P2b 本体）。报告同时给样本内 R²、后半段样本外 R²（前半拟合）、信号强度 bps（|coef|×特征标准差×1e4）与 arcus 中位价差 bps。
- 重叠 horizon 样本使 t 值偏大，只作符号参考。

## HY 领先滞后（峰值 lag，ms；corr 为峰值处，lag 0 corr 与峰值同量级）

| 对 | 盘中 ANT/NVDA/SNDK（srv） | 盘中（recv） | 盘外（srv） |
|---|---|---|---|
| lighter→arcus | −10 / −20 / −20（0.12–0.15） | −20 / −10 / −10 | 0 / −10 / −20（0.14–0.17） |
| oracle→arcus | −200 / −240 / −190（0.045–0.060） | −180 / −170 / −180 | +2410（ANT，corr 0.02，噪声峰）/ −260 / −210 |

两种时钟口径峰值一致：lighter 与 arcus 在 ±20ms 内同时，没有 ≥100ms 的领先；该尺度与场内时间戳偏差同量级，故只能下「无可利用领先」的结论。oracle 在盘内慢于 arcus 约 170–240ms。±1s 处相关约 0。

## Information share

arcus/lighter 界仍极宽（1s 下残差高度共动，排序决定归属）。arcus/oracle 对：oracle 下界三标的两时段全部 ≤ 0.007（盘中 ≤ 0.001），上界盘中 0.53–0.60、盘外 0.02–0.12。P2a 要求标的 IS 下界 > 50%，**不成立**。

## 预测力：增量 R²、样本外 R² 与 bps（1s / 5s）

信号强度（特征 1 个标准差对应的预测移动）oracle ≤ 0.11bp、lighter ≤ 0.21bp；arcus 中位价差 ANT 0.09–0.13bp、NVDA 0.79bp、SNDK 1.16–1.17bp。除 ANT 外信号远小于价差本身，更谈不上覆盖费用；ANT 盘外 lighter 信号与价差同量级但未扣费。

| 标的·时段 | 基础 R²（1s/5s） | +oracle 样本内 | +oracle 样本外 | +lighter 样本外 |
|---|---:|---:|---:|---:|
| ANT 盘中 | 0.0035 / 0.0001 | 0.0035 / 0.0001 | 0.0017 / −0.0084（差于基础） | 0.0001 / −0.0024 |
| ANT 盘外 | 0.0056 / 0.0023 | 0.0057 / 0.0023 | 0.0053 / 0.0012（≈基础） | **0.0140 / 0.0080**（基础 0.0062 / 0.0012） |
| NVDA 盘中 | 0.0296 / 0.0080 | 0.0298 / 0.0084 | 0.0446 / 0.0140（差于基础 0.0527 / 0.0200） | 0.0557 / 0.0169 |
| NVDA 盘外 | 0.0331 / 0.0166 | 0.0332 / 0.0169 | 0.0203 / 0.0101（≈基础） | 0.0234 / 0.0131 |
| SNDK 盘中 | 0.0120 / 0.0035 | 0.0122 / 0.0035 | 0.0244 / 0.0049（≈基础） | 0.0246 / 0.0049 |
| SNDK 盘外 | 0.0188 / 0.0065 | 0.0188 / 0.0065 | 0.0185 / 0.0080（≈基础） | 0.0191 / 0.0092 |

结论（探索性样本）：oracle 偏离的样本内增量 R² ≤ 0.0004、样本外从不改善且信号 ≤ 0.11bp ≪ 价差，P2b 以 oracle 为标的代理**不支持**；lighter 偏离仅在盘外 ANT 的样本外有可观增量。P2a 同样不支持。正式判定须以 ≥10 个交易日数据在 08/09 复跑，本票不关。

## 变异证明（`entropy_arb/cross/discovery.py`，行号为当前版本）

- `:66` lag 索引取反 → `test_hy_peak_at_known_lead` 红（峰值 −30ms）。
- `:52` lag 标签整体 +10ms → `test_hy_peak_at_known_lead`、`test_hy_symmetric_when_no_lead` 红。
- `:81` `ofi_increment` 返回取反 → `test_ofi_increment_cases` 红（−4.0 == 4.0）。
- `:154` IS 权重 `(α₂,−α₁)` 改 `(−α₁,α₂)` → `test_information_share_bounds_identify_driver`、`test_information_share_windows_no_cross_join_diffs` 红。
- `:89` OLS 系数 ×1.5 → `test_ols_recovers_known_coefficients`、`test_incremental_r2_detects_added_signal` 红。
- `:99` R² 改 `resid/tss − 1` → 同上两测试红。
- `:108` 增量 R² 的全模型改回基础模型 → `test_incremental_r2_detects_added_signal` 红。

均已还原，复跑 `tests/test_discovery.py` 7 passed。

## 未检范围

完整正式盘仅 1 天；未录独立现货报价（P2b 的标的以 oraclePrices 代理）；OFI 由 BBO 顶档而非全 L2 计算；假日未排除（12-10/11 非假日，无影响）；100ms horizon 的 OFI 个别组为小负 t，未深入。
