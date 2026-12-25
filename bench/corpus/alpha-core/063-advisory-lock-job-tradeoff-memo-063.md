---
title: '定时任务会话级咨询锁防重（架构权衡纪要 #63）'
canonical_id: alpha-core/063-advisory-lock-job-tradeoff-memo-063.md
note_type: adr
status: active
tags:
- postgresql
- locking
- tradeoff-memo
aliases:
- pg_try_advisory_lock 架构权衡纪要
- 分布式事务 r063
summary: 针对 svc-order 的分布式事务场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-order` 的分布式事务重构时，评审组对比了两条路线：

- **方案甲（偏重 跨节点互斥）**：主要依赖 `pg_try_advisory_lock` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `63ms`。
- **方案乙（偏重 事务级与会话级）**：引入 `lock_key_bigint` 与 `session_scope` 异步协调，峰值抗压更好但需承担断连自动释放带来的额外运维成本。

## 最终决议

现阶段流量规模在 `2600` QPS 左右，优先落地风险更低的方案甲，并将 `r063` 监控基线沉淀为下季度演进依据。
