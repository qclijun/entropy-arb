# Triage Labels

五个规范角色沿用默认名字；本地 markdown tracker 下它们写在票的 `Status:` 行。

| 规范角色 | 本仓库取值 | 含义 |
| --- | --- | --- |
| `needs-triage` | `needs-triage` | 维护者需要评估 |
| `needs-info` | `needs-info` | 等待报告者补充信息 |
| `ready-for-agent` | `ready-for-agent` | 规格齐备，可交给 agent 自主完成 |
| `ready-for-human` | `ready-for-human` | 需要人工实现 |
| `wontfix` | `wontfix` | 不予处理 |

skill 提到某个角色时，用本表「本仓库取值」列。执行图现有的 `todo`/`done`、决策图的 `open`/`resolved` 是该图自己的完成度状态；triage 落标签时另加一行，不覆盖它们。
