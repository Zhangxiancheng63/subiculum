---
title: '核心域六边形端口适配器分层（架构权衡纪要 #83）'
canonical_id: alpha-core/083-hexagonal-ports-tradeoff-memo-083.md
note_type: adr
status: active
tags:
- architecture
- adr
- tradeoff-memo
aliases:
- PortInterface 架构权衡纪要
- 架构 ADR r083
summary: 针对 svc-inventory 的架构 ADR场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-inventory` 的架构 ADR重构时，评审组对比了两条路线：

- **方案甲（偏重 依赖倒置）**：主要依赖 `PortInterface` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `27ms`。
- **方案乙（偏重 存储可替换）**：引入 `StorageAdapter` 与 `DomainEvent` 异步协调，峰值抗压更好但需承担单测替身解耦带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r083` 监控基线沉淀为下季度演进依据。
