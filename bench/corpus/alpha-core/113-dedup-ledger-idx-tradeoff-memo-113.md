---
title: '账务流水唯一约束防并发重记（架构权衡纪要 #113）'
canonical_id: alpha-core/113-dedup-ledger-idx-tradeoff-memo-113.md
note_type: adr
status: active
tags:
- ledger
- idempotency
- tradeoff-memo
aliases:
- biz_ref_no 架构权衡纪要
- 分布式事务 r113
summary: 针对 svc-dispatch 的分布式事务场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-dispatch` 的分布式事务重构时，评审组对比了两条路线：

- **方案甲（偏重 数据库兜底）**：主要依赖 `biz_ref_no` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `20ms`。
- **方案乙（偏重 资金零差错）**：引入 `UNIQUE_VIOLATION_23505` 与 `on_conflict_do_nothing` 异步协调，峰值抗压更好但需承担自然键幂等带来的额外运维成本。

## 最终决议

现阶段流量规模在 `350` QPS 左右，优先落地风险更低的方案甲，并将 `r113` 监控基线沉淀为下季度演进依据。
