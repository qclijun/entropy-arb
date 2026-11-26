# SPY 跨场所挂单对冲：运维上线与人工恢复清单

对应策略规格：[`docs/strategies/spy-maker-hedge-spec.md`](spy-maker-hedge-spec.md)  
执行工单：[工单 11（运维上线准备与 preflight）](../../.scratch/spy-maker-hedge-build/issues/11-ops-go-live-prep.md)  
运行配置：[`live/config-spy.yaml`](../../live/config-spy.yaml)（独立实盘账本 `live/logs/spy-live.db`）

> 严禁在未完成以下准备前解除 `spy-maker.service` 禁用状态；所有恢复操作先停服、核对真实持仓、再跑 `--ack-risk` 启动校验。

---

## 1. 上线前四步准备（开实盘前逐项完成）

### 第 1 步：两所独立入金（互不抵扣）

1. **Arcus（mainnet `accountIndex=0`）**：通过 BridgeVault 存入 `USDG` 至至少 `capital.side_usd`（当前 `$1,000`）。
2. **Lighter RH（chain ID `466324`，account `47768`）**：存入 `USDG` 至至少 `capital.side_usd`（当前 `$1,000`）。
3. **验证互不抵扣与可读性**：两所保证金独立计险，任一所占比 `>= 60%`（`margin_l2`）立即触发 `L2` 撤单告警。

### 第 2 步：调整 Lighter RH SPY 杠杆至 ≥ 5x

RH `SPY`（market 26）默认初始保证金率为 `50%`（`2x` 杠杆），在 `pos_cap_usd = $2,000`、`side_usd = $1,000` 下满仓占用为 `100% > 40%`，`--preflight` 会直接拦截并报错。

1. 在 Lighter RH 账户界面或签名工具将 `SPY`（market 26）初始保证金率调整至 **`<= 20%`（即杠杆 ≥ 5x，如 5x–10x）**，使 `$2,000` 满仓占用 `<= 40%`（`$400 / $1,000`）。
2. 在实盘前跑一遍沙盒与最小单门（工单 10）验证真实仓位字段回读与 `U1/U5/U7`。

### 第 3 步：配置 Telegram 告警并验通

1. 编辑仓库根 `.env`（保持 `chmod 600`，绝不提交）：
   ```bash
   TELEGRAM_BOT_TOKEN=<bot_token>
   TELEGRAM_CHAT_ID=<chat_id>
   ```
2. 跑一条命令 preflight 并真实发一次测试消息：
   ```bash
   .venv/bin/python -m entropy_arb.maker.spy_runner \
     --config live/config-spy.yaml --preflight --ping-telegram \
     --json logs/spy-preflight-latest.json
   ```
   确认输出全部 `PASS`（若 `boost_window` 尚未核实，第 1 项为 `WARN` 且不允许开仓）。

### 第 4 步：核实加成窗口并启用守护进程

1. 人工从 Arcus 官方活动页面或公告核实真实加成时段与计分口径后，更新 `live/config-spy.yaml` 的 `boost_window`（`verified: true`、`source`、`verified_at`、`sessions`）。
2. 启动并设置开机自启：
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now spy-maker.service
   systemctl --user status spy-maker.service --no-pager
   ```

---

## 2. 日常监控命令

- **一条命令上线前/运行前核验**：
  ```bash
  .venv/bin/python -m entropy_arb.maker.spy_runner --config live/config-spy.yaml --preflight
  ```
- **深度采样覆盖率与进程缺口检查**（`>10 min` 未采样或缺口检测返回退出码 `1`）：
  ```bash
  .venv/bin/python tools/spy_depth_sampler.py coverage --gap-min 5 --max-age-min 10
  systemctl --user status spy-depth-sampler.service --no-pager
  ```
- **实盘心跳、限频余量、盘口新鲜度与台北日汇总**：
  ```bash
  journalctl --user -u spy-maker.service -f
  journalctl --user -u spy-maker.service -g '\[monitor\]|\[daily-summary\]' -n 50 --no-pager
  ```
  - `[monitor]` 每 60 s 输出：风控级别、触发器、当前未平批次、Arcus/RH 盘口年龄、断连状态、采样最新年龄与缺口数、Arcus order/cancel 限频余量。
  - `[daily-summary]` 跨台北 `00:00` 输出：上一台北日 `REDUCE_ONLY` 与 `L1` 的触发次数及峰值（不推 Telegram）。

---

## 3. L2 / L3 / HALT 人工恢复七步可执行清单

当收到 Telegram `[L2]`、`[L3]`、`[HALT]` 或 `[reconcile]` 告警，或进程以退出码 `2`/`3` 停止时，**严格按以下七步执行**（不直接删库、不跳过对账）：

### 步骤 1：停服并确认挂单与守护进程已停
```bash
systemctl --user stop spy-maker.service
systemctl --user status spy-maker.service --no-pager
```
若仍担心在途挂单，直接查看两所网页端/只读 API 确认 Arcus `SPY-USD` 无活动挂单（进程退出会自动 `cancel_all` 且 15 s dead-man 兜底）。

### 步骤 2：检查账本锁存原因、最近事件与未平批次
```bash
.venv/bin/python -c '
from entropy_arb.maker.ledger import Ledger
led = Ledger("live/logs/spy-live.db")
print("latest risk_level:", led.events("risk_level")[-10:])
print("latest reconcile_adjust:", led.events("reconcile_adjust")[-5:])
print("latest corporate_event:", led.events("corporate_event")[-5:])
arcus_venues = sorted({e["venue"] for e in led.events() if e.get("market") == "SPY-USD" and e.get("venue")}) or ["arcus"]
rh_venues = sorted({e["venue"] for e in led.events() if e.get("market") == "SPY" and e.get("venue")}) or ["lighter-rh"]
for v in arcus_venues:
    print(f"arcus[{v}] inv=", led.inventory("SPY-USD", v), "open_batch=", led.open_batch("SPY-USD", v))
for v in rh_venues:
    print(f"rh[{v}] inv=", led.inventory("SPY", v))
led.close()
'
```
并回看崩溃前日志：
```bash
journalctl --user -u spy-maker.service -n 100 --no-pager
```

### 步骤 3：只读核对两所真实持仓与资金状态
```bash
.venv/bin/python -c '
import asyncio, aiohttp
from dotenv import load_dotenv
from entropy_arb.maker.venue_arcus import ArcusVenue
from entropy_arb.maker.venue_lighter import LighterHedgeVenue

async def check():
    load_dotenv()
    async with aiohttp.ClientSession() as s:
        a = ArcusVenue.from_env("SPY-USD", s, testnet=False); await a.load()
        r = LighterHedgeVenue.from_rh_env(s, "SPY"); await r.load(); r.init_signer()
        try:
            print("arcus pos:", await a.position("SPY-USD"), "equity:", await a.equity(), "rl:", await a.rate_limit())
            print("rh pos:", await r.position("SPY"), "equity:", await r.equity(), "imf:", (await r.market_imf())[0], "status:", await r.market_status())
        finally:
            await r.close()
asyncio.run(check())
'
```

### 步骤 4：按告警原因处置根因（含公司行动与强平分支）

- **`margin`（保证金 ≥ 60%）**：向对应交易所补足 USDG 保证金，或手动减仓后再恢复。
- **`campaign_loss_limit_usd`（`total_loss` 耗尽，已置 `strategy_disabled`）**：立即停止策略并复盘，**禁止**仅靠 `--ack-risk` 重开；须重新评估并明确批准新活动预算。
- **`unhedged` / `hedge_failed` / `batch_hold_l3`**：先核对两腿真实仓位差额；若 RH 无法恢复，应在交易所界面手动减仓或由下一步重启对冲补齐，确保净敞口回到容差内。
- **`reconcile_adjust` / `startup_reconcile`（HALT）**：查明未知成交或漏记事件原因，必要时在交易所先平至干净一致状态或补齐账本依据；若因真实仓位读数异常导致，绝不强行启动。
- **`corporate_event`（L3，拆股/RH 退市结算）**：
  1. 确认 RH 结算成交（`market-settlement`）已入账且 Arcus 剩余腿已匹配或手动清零。
  2. 若 Lighter 重新上市新 SPY 合约（新 `market_id`）：先按规格 §7 重新完成新合约准入核对，确认新 `market_id` 交易正常后，把该 Arcus 事件 `id` 加入 `live/config-spy.yaml` 的 `corporate.reviewed_action_ids`（仅在确认新市场准入后才加入！）。
- **`liquidation`（HALT）**：全面检查账户强平记录、剩余权益与风控阈值，确认原因并补充保证金后再考虑恢复。

### 步骤 5：预检并人工确认解除锁存（跑通重启七步）

1. 先带 `--ack-risk` 跑一遍 `--preflight`，确认除风险确认外其余全部 `PASS`：
   ```bash
   .venv/bin/python -m entropy_arb.maker.spy_runner \
     --config live/config-spy.yaml --preflight --ack-risk
   ```
2. 执行**单步恢复运行**（触发 `Core.start(ack_risk=True)`：写入 `risk_ack` → `cancel_all` → 补拉两所 fills → 严格对账 → 恢复批次与首笔时间 → 解决不明单 → 差额对冲 → 退出清理）：
   ```bash
   .venv/bin/python -m entropy_arb.maker.spy_runner \
     --config live/config-spy.yaml --ack-risk --max-steps 1
   ```
   确认退出码为 `0` 且日志无报错。

### 步骤 6：恢复 systemd 服务运行
```bash
systemctl --user reset-failed spy-maker.service
systemctl --user start spy-maker.service
```

### 步骤 7：核对恢复后的首条监控输出
```bash
systemctl --user status spy-maker.service --no-pager
journalctl --user -u spy-maker.service -n 30 --no-pager
```
确认看到 `READY=1` 启动完成、风控级别回到 `L0`（或预期的 `REDUCE_ONLY`）、首条 `[monitor]` 盘口年龄 `<= 5s` 且未平批次与真实仓位一致。
