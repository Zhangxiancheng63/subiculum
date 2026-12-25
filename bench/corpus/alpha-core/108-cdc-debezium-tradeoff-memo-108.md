---
title: '逻辑复制槽变更捕获消费约束（架构权衡纪要 #108）'
canonical_id: alpha-core/108-cdc-debezium-tradeoff-memo-108.md
note_type: adr
status: active
tags:
- cdc
- postgresql
- tradeoff-memo
aliases:
- max_slot_wal_keep_size 架构权衡纪要
- 架构 ADR r108
summary: 针对 svc-inventory 的架构 ADR场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-inventory` 的架构 ADR重构时，评审组对比了两条路线：

- **方案甲（偏重 槽滞留磁盘保护）**：主要依赖 `max_slot_wal_keep_size` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `60ms`。
- **方案乙（偏重 重放幂等）**：引入 `pg_replication_slots` 与 `lsn_flush` 异步协调，峰值抗压更好但需承担变更流顺序带来的额外运维成本。

## 最终决议

现阶段流量规模在 `800` QPS 左右，优先落地风险更低的方案甲，并将 `r108` 监控基线沉淀为下季度演进依据。
