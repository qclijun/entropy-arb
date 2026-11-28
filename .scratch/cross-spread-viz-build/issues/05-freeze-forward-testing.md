# 05: 冻结参数与样本外前向检验闭环

**What to build:** 参照规格 `docs/strategies/cross-spread-viz-spec.md` §6.1、§7、§9、§10，落地参照 SNDK 先例的防过拟合样本外检验闭环：在 `研究台` 顶栏内联参数条接入「❄ 冻结当前参数」入口与确认框，由后端校验参数护栏并强制取该回归配对在磁盘上已落盘的最新 tick 作为 `freeze_ts`，连同完整参数快照、当前费率快照与冻结时样本内基线摘要写入不可原地编辑、不可通过界面删除的独立冻结单（同一回归配对同时最多 1 张 `active` 单，重冻自动将旧单标为 `superseded` 并统计累计作废次数）；启用最左导轨 `前向检验` 独立模式，展示全部 `active` 与默认折叠保留的 `superseded` 冻结单，每次查看时由后端调用共享加载器与 `sim` 按需现算 `t > freeze_ts` 开平的回合（允许读 `freeze_ts - window` 预热中枢但不泄漏入场），以 72 小时为进度条参考线，并排对照冻结时样本内日均收益、展示 `ex-best` 与资金费提示；当 `record/fees.yaml` 后续变动导致当前费率与冻结单快照不一致时高亮提示「费率已变，须作废重冻」；点任一冻结单展开同款偏离归零三联图并标出 `freeze_ts` 竖线。

**Blocked by:** 03 (单配对交互调参、参数硬护栏与子进程全量重跑队列)

**Status:** done

- [x] 单测验证冻结单不可原地编辑、不提供删除入口、`freeze_ts` 强制取服务端最新已落盘 tick（忽略或拒绝前端传入的历史时间）、同回归配对重冻自动将旧单置 `superseded` 且保留历史记录与作废计数
- [x] 单测验证前向计算允许读 `freeze_ts - window` 预热中枢，但严格只统计 `t > freeze_ts` 开平的回合，不把冻结前信号泄漏到前向结果
- [x] 当 `record/fees.yaml` 费率与冻结单快照不一致时，接口与界面高亮「费率已变，须作废重冻」
- [x] `前向检验` 页清晰展示「样本外前向（已累计 X 小时 / 72h）」进度条、样本内基线对照、作废单折叠区及带 `freeze_ts` 竖线的联动三联图
- [x] 全部单测与 `scripts/check.sh` 通过

## 实现记录（2026-11-28）

- `entropy_arb/xviz/freezes.py`：冻结单 `logs/xviz/freezes/<UTC 时间戳>-<配对>.json`，写一次后 `chmod 0444`，代码里没有任何改写/删除路径，HTTP 只有 `GET/POST /api/freezes` 与 `GET /api/freezes/{id}`（PUT/PATCH/DELETE 均 405）。重冻不改旧文件，而是在旁边写 `<旧 id>.superseded.json`（`at`、`by`），状态与作废次数由标记文件推出。
- `freeze_ts` = 两腿磁盘上最新一行 tick 的较小者（明文 CSV 只读尾部 64 KB）；请求体带 `freeze_ts` 直接 400；参数一律过 `guard.check`。冻结时记下两腿当前费率（`fees.yaml` + 最新 manifest）与该费率下的样本内基线 KPI（Run 的天数）。
- 前向：从 `day_of(freeze_ts - window)` 起读报价，`sim.spreads(start_ts=freeze_ts + 1)` 后再 `simulate`，所以只在冻结后的拍上决策/成交；图表序列从 `freeze_ts - window` 开始（中枢相同）以便看到冻结前后。`progress_pct = 前向有效小时 / 72`，另给墙钟小时。每次查看现算，无定时任务。`fee_changed` = 当前算出的往返费 ≠ 快照。
- 前端：研究台「❄ 冻结当前参数」（冻结图上正在显示的参数，确认框说明 freeze_ts 由服务端取）；`前向检验` 页 active 表（进度条、前向 $/天、ex-best、冻结时样本内 $/天、作废次数、费率/资金费提示）、superseded 折叠区、点行展开带 `freeze_ts` 竖线的三联图与「样本外前向 vs 冻结时样本内基线」对照。图表代码抽成 `chartView`，研究台与前向页各一份。
- 验证：`tests/test_xviz_freeze.py`（服务端定时、拒收客户端 `freeze_ts`、只读文件、405、重冻作废与计数、费率变动；跨冻结点持仓的回合不进入前向、首个前向拍中枢等于全历史中枢、前向回合与独立计算一致）；`scripts/check.sh` 602 passed；真实数据上 headless Chrome 验过冻结→前向页（冻结单写在临时目录，未写入 `logs/xviz/freezes`）。
