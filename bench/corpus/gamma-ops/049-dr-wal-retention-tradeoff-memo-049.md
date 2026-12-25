---
title: '时间点恢复归档保留与成本核算（架构权衡纪要 #49）'
canonical_id: gamma-ops/049-dr-wal-retention-tradeoff-memo-049.md
note_type: adr
status: active
tags:
- backup
- postgresql
- tradeoff-memo
aliases:
- archive_timeout_s 架构权衡纪要
- 容量估算与灾备 r049
summary: 针对 k8s-scheduler 的容量估算与灾备场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `k8s-scheduler` 的容量估算与灾备重构时，评审组对比了两条路线：

- **方案甲（偏重 任意秒级回档）**：主要依赖 `archive_timeout_s` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `18ms`。
- **方案乙（偏重 存储分层）**：引入 `pitr_retention_days` 与 `cold_tier_gb` 异步协调，峰值抗压更好但需承担归档失败告警带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r049` 监控基线沉淀为下季度演进依据。
