---
title: '舱壁隔离防止慢商户拖垮网关（架构权衡纪要 #90）'
canonical_id: beta-api/090-rl-bulkhead-pool-tradeoff-memo-090.md
note_type: adr
status: active
tags:
- resilience
- bulkhead
- tradeoff-memo
aliases:
- semaphore_permits 架构权衡纪要
- 限流熔断 r090
summary: 针对 cache-shard 的限流熔断场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `cache-shard` 的限流熔断重构时，评审组对比了两条路线：

- **方案甲（偏重 线程池隔离）**：主要依赖 `semaphore_permits` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `28ms`。
- **方案乙（偏重 故障爆炸半径）**：引入 `route_group_pool` 与 `isolation_tier` 异步协调，峰值抗压更好但需承担信号量上限带来的额外运维成本。

## 最终决议

现阶段流量规模在 `4800` QPS 左右，优先落地风险更低的方案甲，并将 `r090` 监控基线沉淀为下季度演进依据。
