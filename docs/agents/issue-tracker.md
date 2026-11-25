# Issue tracker: Local markdown

本仓库的工单与规格都是 `.scratch/` 下的 markdown 文件（wayfinder 地图）。

## 约定

- 一张 effort 一个目录：`.scratch/<effort>/`
- 地图：`.scratch/<effort>/map.md`，含 Notes / Decisions so far / Not yet specified / Out of scope
- 工单：`.scratch/<effort>/issues/NN-<slug>.md`，从 `01` 编号，一票一文件
- 交接：`.scratch/<effort>/handoff.md`，「前沿」一节 = 当前该做的票
- 证据与报告：`.scratch/<effort>/assets/`；`.scratch/**` 被 gitignore，入库用 `git add -f`
- 状态行：执行图用 `**Status:** todo | done`，决策图用 `Status: open | resolved`；沿用该图既有取值
- 补充讨论追加到文件末尾 `## Comments`

## 当 skill 说「发布到 issue tracker」

在 `.scratch/<effort>/` 下新建文件（目录不存在就建）。

## 当 skill 说「取相关工单」

读指定路径的文件；用户通常会直接给路径或编号。

## Wayfinding

- **Frontier**：扫 `.scratch/<effort>/issues/`，取编号最小、未完成且未被阻塞的票
- **Claim**：动手前先把状态改成该图在用的「进行中」取值（如 `claimed`）
- **Resolve**：在 `## Answer` / 实现备注下写答案，改状态，并把一行指针（结论 + 链接）追加到 `map.md` 的 Decisions so far
- **Blocking**：头部 `Blocked by: NN, NN`；所列票全部完成才解锁
