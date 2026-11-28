# 决定近实时监控的数据通路

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee: 
Parent: [规划跨所价差回归的可视化界面](../map.md)
Blocked by: 03

## Question

近实时监控如何拿到最新盘口：界面轮询当日正在追加的 CSV，还是让 xcollect 额外推送（本机 socket 等）？需定刷新频率、对 xcollect 的改动边界（只读原则下仍不得控制服务）、中枢在实时场景下怎么滚动计算。
