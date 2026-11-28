# 决定派生数据缓存方案

Type: grilling
Label: wayfinder:grilling
Status: open
Assignee: 
Parent: [规划跨所价差回归的可视化界面](../map.md)
Blocked by: 01, 03

## Question

界面所需的中间价价差、可成交价差、中枢、进出场记录：每次请求从原始 CSV 现算，还是按回归配对 × 日预算并缓存？若缓存：格式、位置、失效条件（参数变化、当日文件仍在追加）、与 xbacktest 是否共用。
