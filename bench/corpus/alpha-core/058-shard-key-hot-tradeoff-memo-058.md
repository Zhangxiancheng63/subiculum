---
title: '大租户分片键倾斜治理方案（架构权衡纪要 #58）'
canonical_id: alpha-core/058-shard-key-hot-tradeoff-memo-058.md
note_type: adr
status: active
tags:
- sharding
- adr
- tradeoff-memo
aliases:
- hash_salt_bucket 架构权衡纪要
- 架构 ADR r058
summary: 针对 svc-dispatch 的架构 ADR场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-dispatch` 的架构 ADR重构时，评审组对比了两条路线：

- **方案甲（偏重 一致性哈希）**：主要依赖 `hash_salt_bucket` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `43ms`。
- **方案乙（偏重 跨分片查询限制）**：引入 `tenant_shard_map` 与 `rebalance_rate` 异步协调，峰值抗压更好但需承担热点打散带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r058` 监控基线沉淀为下季度演进依据。
