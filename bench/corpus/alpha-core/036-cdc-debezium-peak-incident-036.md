---
title: '逻辑复制槽变更捕获消费约束（峰值异常复盘 #36）'
canonical_id: alpha-core/036-cdc-debezium-peak-incident-036.md
note_type: postmortem
status: active
tags:
- cdc
- postgresql
- peak-incident
aliases:
- max_slot_wal_keep_size 峰值异常复盘
- 架构 ADR r036
summary: 针对 svc-dispatch 的架构 ADR场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `800` QPS 的突发流量窗口内，`svc-dispatch` 持续 `5` 分钟出现抖动，异常占比一度升至 `5.3%`，p99 耗时从 `28ms` 攀升至 `742ms`。

## 排查结论

根因集中在 `max_slot_wal_keep_size` 与 `pg_replication_slots` 配合失衡，引发了槽滞留磁盘保护；随后通过限制 `lsn_flush` 并将可疑节点（示例 `198.51.100.42`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `max_slot_wal_keep_size` 的边界校验规则。
2. 对 `svc-billing` 同步更新降级开关，复测 p99 恢复至 `28ms`。
