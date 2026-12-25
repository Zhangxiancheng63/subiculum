---
title: '事件溯源聚合根快照压缩策略（架构权衡纪要 #33）'
canonical_id: alpha-core/033-event-sourcing-snap-tradeoff-memo-033.md
note_type: adr
status: active
tags:
- event-sourcing
- adr
- tradeoff-memo
aliases:
- snapshot_interval_events 架构权衡纪要
- 架构 ADR r033
summary: 针对 svc-order 的架构 ADR场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-order` 的架构 ADR重构时，评审组对比了两条路线：

- **方案甲（偏重 重放开销控制）**：主要依赖 `snapshot_interval_events` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `18ms`。
- **方案乙（偏重 投影重建）**：引入 `aggregate_version` 与 `replay_ms` 异步协调，峰值抗压更好但需承担不可变日志带来的额外运维成本。

## 最终决议

现阶段流量规模在 `800` QPS 左右，优先落地风险更低的方案甲，并将 `r033` 监控基线沉淀为下季度演进依据。
