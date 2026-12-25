---
title: 'gRPC 上下文截止时间传递排查（架构权衡纪要 #73）'
canonical_id: alpha-core/073-grpc-deadline-tradeoff-memo-073.md
note_type: adr
status: active
tags:
- grpc
- timeout
- tradeoff-memo
aliases:
- grpc-timeout 架构权衡纪要
- 微服务排障 r073
summary: 针对 svc-order 的微服务排障场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-order` 的微服务排障重构时，评审组对比了两条路线：

- **方案甲（偏重 截止时间预算）**：主要依赖 `grpc-timeout` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `58ms`。
- **方案乙（偏重 僵尸查询清理）**：引入 `DEADLINE_EXCEEDED` 与 `context.WithTimeout` 异步协调，峰值抗压更好但需承担跨服务透传带来的额外运维成本。

## 最终决议

现阶段流量规模在 `2600` QPS 左右，优先落地风险更低的方案甲，并将 `r073` 监控基线沉淀为下季度演进依据。
