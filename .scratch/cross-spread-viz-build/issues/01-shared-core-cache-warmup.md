# 01: 共享回测核心、报价层缓存与中枢预热

**What to build:** 参照规格 `docs/strategies/cross-spread-viz-spec.md` §3.2、§4、§5、§10，先把共享计算与数据加载层整理干净，再建 Web 界面：把报价加载与单回归配对回测入口从命令行回测工具迁入公共 `cross` 核心供 CLI 与 Web 共用；把滑动窗口中位数抽成可增量单拍推进的状态机并由 `spreads()` 直接复用；引入 `pyarrow` 实现已压缩历史日的 Parquet + snappy 报价层缓存（含参数、源 `.csv.gz` 大小/mtime 与解码/报价函数源码哈希自动失效、临时文件原子 rename、当日明文 CSV 绝不写缓存）；为共享加载器与命令行回测默认开启起始日前 `window` 秒中枢预热，并给 `tools/xbacktest.py` 补齐 `--out <path>`（写出含参数快照的 JSON）与 `stderr` 按行进度；将迁入与新增的公共核心模块纳入 `scripts/check.sh` 的 `mypy` 检查范围。

**Blocked by:** None (can start immediately)

**Status:** todo

- [ ] 抽取的增量滑动中位数状态机在有断档、预热期与正常区间上与原 `spreads()` 逐比特一致
- [ ] 已压缩历史日命中 Parquet + snappy 缓存且文件元数据记录缓存键；参数、源 `.csv.gz` 或解码/报价源码任一变化即自动失效重建；当日明文 CSV 绝不写缓存
- [ ] 并发写入通过临时文件原子 rename 安全完成
- [ ] `tools/xbacktest.py` 支持 `--out <path>` 写出含参数快照的 JSON 并在 `stderr` 逐行打印进度，默认开启 `window` 秒中枢预热（实现记录说明与预热前结果差异），保持 Python 3.12 `fork` 与顶层可 pickle 约束
- [ ] 迁入的公共核心模块纳入 `scripts/check.sh` 的 `mypy` 范围且全量测试与类型检查通过
