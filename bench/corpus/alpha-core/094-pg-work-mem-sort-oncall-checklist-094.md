---
title: '排序落盘与临时文件暴涨调优（值班处置清单 #94）'
canonical_id: alpha-core/094-pg-work-mem-sort-oncall-checklist-094.md
note_type: troubleshooting
status: active
tags:
- postgresql
- tuning
- oncall-checklist
aliases:
- work_mem 值班处置清单
- SQLite与PG调优 r094
summary: 针对 svc-dispatch 的SQLite与PG调优场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-dispatch` 告警后先核对近 `15` 分钟错误率是否突破 `7.8%` 以及 `svc-billing` 是否有同步波动。
2. 检查运行时配置 `work_mem` 与 `temp_bytes` 是否在近期变更中偏离基线（参考编号 `r094`）。
3. 若判定受内存排序溢出或并发乘数风险影响，立即按应急开关收敛 `hash_spill` 并记录示例节点 `192.0.2.24` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `360ms` 以上超过 `15` 分钟，升级至领域值班负责人协同排查聚合分批。
