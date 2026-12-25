---
title: '局部索引加速待处理任务队列（架构权衡纪要 #68）'
canonical_id: alpha-core/068-pg-partial-idx-tradeoff-memo-068.md
note_type: adr
status: active
tags:
- postgresql
- index
- tradeoff-memo
aliases:
- WHERE_status_pending 架构权衡纪要
- SQLite与PG调优 r068
summary: 针对 svc-dispatch 的SQLite与PG调优场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-dispatch` 的SQLite与PG调优重构时，评审组对比了两条路线：

- **方案甲（偏重 索引瘦身）**：主要依赖 `WHERE_status_pending` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `55ms`。
- **方案乙（偏重 查询计划匹配）**：引入 `idx_scan_count` 与 `index_size_kb` 异步协调，峰值抗压更好但需承担冷热分离带来的额外运维成本。

## 最终决议

现阶段流量规模在 `2600` QPS 左右，优先落地风险更低的方案甲，并将 `r068` 监控基线沉淀为下季度演进依据。
