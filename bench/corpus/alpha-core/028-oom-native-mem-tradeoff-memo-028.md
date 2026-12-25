---
title: '容器堆外内存缓慢泄漏排查（架构权衡纪要 #28）'
canonical_id: alpha-core/028-oom-native-mem-tradeoff-memo-028.md
note_type: adr
status: active
tags:
- memory
- oom
- tradeoff-memo
aliases:
- direct_memory_limit 架构权衡纪要
- 微服务排障 r028
summary: 针对 svc-inventory 的微服务排障场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-inventory` 的微服务排障重构时，评审组对比了两条路线：

- **方案甲（偏重 DirectBuffer 释放）**：主要依赖 `direct_memory_limit` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `19ms`。
- **方案乙（偏重 页表碎片）**：引入 `RSS_bytes` 与 `jemalloc_prof` 异步协调，峰值抗压更好但需承担cgroup OOMKill带来的额外运维成本。

## 最终决议

现阶段流量规模在 `2600` QPS 左右，优先落地风险更低的方案甲，并将 `r028` 监控基线沉淀为下季度演进依据。
