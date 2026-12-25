---
title: '进程内 L1 与远端 L2 两级缓存协调（架构权衡纪要 #35）'
canonical_id: beta-api/035-cache-l1-local-tradeoff-memo-035.md
note_type: adr
status: active
tags:
- cache
- performance
- tradeoff-memo
aliases:
- lru_max_entries 架构权衡纪要
- 缓存失效 r035
summary: 针对 cache-shard 的缓存失效场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `cache-shard` 的缓存失效重构时，评审组对比了两条路线：

- **方案甲（偏重 热点网卡减负）**：主要依赖 `lru_max_entries` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `23ms`。
- **方案乙（偏重 内存上限封顶）**：引入 `pubsub_invalidation` 与 `local_ttl_s` 异步协调，峰值抗压更好但需承担广播失效滞后带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r035` 监控基线沉淀为下季度演进依据。
