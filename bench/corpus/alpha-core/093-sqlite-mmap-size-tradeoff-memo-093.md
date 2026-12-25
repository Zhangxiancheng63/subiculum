---
title: 'SQLite 只读页缓存与映射优化（架构权衡纪要 #93）'
canonical_id: alpha-core/093-sqlite-mmap-size-tradeoff-memo-093.md
note_type: adr
status: active
tags:
- sqlite
- tuning
- tradeoff-memo
aliases:
- PRAGMA_cache_size 架构权衡纪要
- SQLite与PG调优 r093
summary: 针对 svc-order 的SQLite与PG调优场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-order` 的SQLite与PG调优重构时，评审组对比了两条路线：

- **方案甲（偏重 读延迟降低）**：主要依赖 `PRAGMA_cache_size` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `50ms`。
- **方案乙（偏重 虚拟地址开销）**：引入 `PRAGMA_mmap_size` 与 `temp_store_MEMORY` 异步协调，峰值抗压更好但需承担内存上限核算带来的额外运维成本。

## 最终决议

现阶段流量规模在 `2600` QPS 左右，优先落地风险更低的方案甲，并将 `r093` 监控基线沉淀为下季度演进依据。
