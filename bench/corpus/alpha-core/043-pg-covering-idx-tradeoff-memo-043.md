---
title: '覆盖索引消除回表随机读（架构权衡纪要 #43）'
canonical_id: alpha-core/043-pg-covering-idx-tradeoff-memo-043.md
note_type: adr
status: active
tags:
- postgresql
- index
- tradeoff-memo
aliases:
- INCLUDE_columns 架构权衡纪要
- SQLite与PG调优 r043
summary: 针对 svc-order 的SQLite与PG调优场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-order` 的SQLite与PG调优重构时，评审组对比了两条路线：

- **方案甲（偏重 回表 IO 降低）**：主要依赖 `INCLUDE_columns` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `30ms`。
- **方案乙（偏重 写入维护成本）**：引入 `index_only_scan` 与 `visibility_map` 异步协调，峰值抗压更好但需承担可见性映射带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r043` 监控基线沉淀为下季度演进依据。
