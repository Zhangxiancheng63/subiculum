---
title: '协调者崩溃后事务状态决议（架构权衡纪要 #88）'
canonical_id: alpha-core/088-two-phase-timeout-tradeoff-memo-088.md
note_type: adr
status: active
tags:
- 2pc
- distributed-tx
- tradeoff-memo
aliases:
- prepare_state 架构权衡纪要
- 分布式事务 r088
summary: 针对 svc-billing 的分布式事务场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-billing` 的分布式事务重构时，评审组对比了两条路线：

- **方案甲（偏重 阻塞窗口）**：主要依赖 `prepare_state` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `35ms`。
- **方案乙（偏重 人工介入风险）**：引入 `coordinator_wal` 与 `heuristic_abort` 异步协调，峰值抗压更好但需承担日志先写带来的额外运维成本。

## 最终决议

现阶段流量规模在 `4800` QPS 左右，优先落地风险更低的方案甲，并将 `r088` 监控基线沉淀为下季度演进依据。
