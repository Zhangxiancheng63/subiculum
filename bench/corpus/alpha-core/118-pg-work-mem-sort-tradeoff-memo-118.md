---
title: '排序落盘与临时文件暴涨调优（架构权衡纪要 #118）'
canonical_id: alpha-core/118-pg-work-mem-sort-tradeoff-memo-118.md
note_type: adr
status: active
tags:
- postgresql
- tuning
- tradeoff-memo
aliases:
- work_mem 架构权衡纪要
- SQLite与PG调优 r118
summary: 针对 svc-inventory 的SQLite与PG调优场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-inventory` 的SQLite与PG调优重构时，评审组对比了两条路线：

- **方案甲（偏重 内存排序溢出）**：主要依赖 `work_mem` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `48ms`。
- **方案乙（偏重 聚合分批）**：引入 `temp_bytes` 与 `hash_spill` 异步协调，峰值抗压更好但需承担并发乘数风险带来的额外运维成本。

## 最终决议

现阶段流量规模在 `350` QPS 左右，优先落地风险更低的方案甲，并将 `r118` 监控基线沉淀为下季度演进依据。
