---
title: '无锁只读配置快照热加载（架构权衡纪要 #38）'
canonical_id: alpha-core/038-config-reload-rcu-tradeoff-memo-038.md
note_type: adr
status: active
tags:
- concurrency
- config
- tradeoff-memo
aliases:
- atomic_ptr_swap 架构权衡纪要
- 架构 ADR r038
summary: 针对 svc-ledger 的架构 ADR场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-ledger` 的架构 ADR重构时，评审组对比了两条路线：

- **方案甲（偏重 双缓冲切换）**：主要依赖 `atomic_ptr_swap` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `29ms`。
- **方案乙（偏重 校验后生效）**：引入 `schema_checksum` 与 `rollback_version` 异步协调，峰值抗压更好但需承担零锁读取带来的额外运维成本。

## 最终决议

现阶段流量规模在 `350` QPS 左右，优先落地风险更低的方案甲，并将 `r038` 监控基线沉淀为下季度演进依据。
