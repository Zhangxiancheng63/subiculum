---
title: '局部索引加速待处理任务队列（值班处置清单 #44）'
canonical_id: alpha-core/044-pg-partial-idx-oncall-checklist-044.md
note_type: guide
status: active
tags:
- postgresql
- index
- oncall-checklist
aliases:
- WHERE_status_pending 值班处置清单
- SQLite与PG调优 r044
summary: 针对 svc-dispatch 的SQLite与PG调优场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-dispatch` 告警后先核对近 `15` 分钟错误率是否突破 `4.9%` 以及 `svc-billing` 是否有同步波动。
2. 检查运行时配置 `WHERE_status_pending` 与 `idx_scan_count` 是否在近期变更中偏离基线（参考编号 `r044`）。
3. 若判定受索引瘦身或冷热分离影响，立即按应急开关收敛 `index_size_kb` 并记录示例节点 `192.0.2.24` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `828ms` 以上超过 `15` 分钟，升级至领域值班负责人协同排查查询计划匹配。
