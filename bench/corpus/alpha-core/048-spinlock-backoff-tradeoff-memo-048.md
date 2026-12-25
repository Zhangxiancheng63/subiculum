---
title: '高争用内存锁自旋退避改进（架构权衡纪要 #48）'
canonical_id: alpha-core/048-spinlock-backoff-tradeoff-memo-048.md
note_type: adr
status: active
tags:
- concurrency
- performance
- tradeoff-memo
aliases:
- yield_threshold 架构权衡纪要
- 并发锁治理 r048
summary: 针对 svc-order 的并发锁治理场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-order` 的并发锁治理重构时，评审组对比了两条路线：

- **方案甲（偏重 锁粒度拆分）**：主要依赖 `yield_threshold` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `35ms`。
- **方案乙（偏重 CPU 空转消除）**：引入 `contention_rate` 与 `sharded_mutex` 异步协调，峰值抗压更好但需承担分桶哈希锁带来的额外运维成本。

## 最终决议

现阶段流量规模在 `2600` QPS 左右，优先落地风险更低的方案甲，并将 `r048` 监控基线沉淀为下季度演进依据。
