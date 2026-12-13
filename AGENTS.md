# entropy-arb

## 跨会话工作（wayfinder 票）

- 当前做的票看 `.scratch/*/handoff.md` 的「前沿」一节（多张图时取 mtime 最新的）；票正文在同目录 `issues/`，一票一文件。
- 报告与证据放 `.scratch/<map>/assets/`；`.scratch/**` 被 gitignore，入库需要 `git add -f`。
- 检查命令：`scripts/check.sh`；`git config core.hooksPath scripts/hooks` 可把它挂成提交前检查。
- 交易规格以 `docs/strategies/*.md` 为准，术语以 `GLOSSARY.md` 为准。
- ONDO 实盘复盘（成交、对冲成本、挂单覆盖、mid 偏移）见 [ONDO 策略规格 §10](docs/strategies/ondo-lp-maker-spec.md#10-实盘复盘)。

## Agent skills

### Issue tracker

工单是 `.scratch/<effort>/` 下的 markdown（`map.md` + `issues/NN-*.md` + `handoff.md`）。见 `docs/agents/issue-tracker.md`。

### Triage labels

五个规范角色沿用默认名字。见 `docs/agents/triage-labels.md`。

### Domain docs

单上下文：根 `GLOSSARY.md`，ADR 在 `docs/adr/`。见 `docs/agents/domain.md`。
