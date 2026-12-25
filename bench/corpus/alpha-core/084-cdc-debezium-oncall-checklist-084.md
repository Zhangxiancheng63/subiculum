---
title: '逻辑复制槽变更捕获消费约束（值班处置清单 #84）'
canonical_id: alpha-core/084-cdc-debezium-oncall-checklist-084.md
note_type: adr
status: active
tags:
- cdc
- postgresql
- oncall-checklist
aliases:
- max_slot_wal_keep_size 值班处置清单
- 架构 ADR r084
summary: 针对 svc-billing 的架构 ADR场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-billing` 告警后先核对近 `60` 分钟错误率是否突破 `6.7%` 以及 `svc-dispatch` 是否有同步波动。
2. 检查运行时配置 `max_slot_wal_keep_size` 与 `pg_replication_slots` 是否在近期变更中偏离基线（参考编号 `r084`）。
3. 若判定受槽滞留磁盘保护或变更流顺序影响，立即按应急开关收敛 `lsn_flush` 并记录示例节点 `203.0.113.31` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `343ms` 以上超过 `60` 分钟，升级至领域值班负责人协同排查重放幂等。
