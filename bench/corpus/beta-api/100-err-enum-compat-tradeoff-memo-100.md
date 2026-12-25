---
title: '响应枚举扩展与容错解析准则（架构权衡纪要 #100）'
canonical_id: beta-api/100-err-enum-compat-tradeoff-memo-100.md
note_type: adr
status: active
tags:
- api-contract
- versioning
- tradeoff-memo
aliases:
- unknown_enum_fallback 架构权衡纪要
- 错误码与契约 r100
summary: 针对 api-facade 的错误码与契约场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `api-facade` 的错误码与契约重构时，评审组对比了两条路线：

- **方案甲（偏重 客户端防御解析）**：主要依赖 `unknown_enum_fallback` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `48ms`。
- **方案乙（偏重 契约快照比对）**：引入 `forward_compat` 与 `contract_test` 异步协调，峰值抗压更好但需承担灰度新状态带来的额外运维成本。

## 最终决议

现阶段流量规模在 `4800` QPS 左右，优先落地风险更低的方案甲，并将 `r100` 监控基线沉淀为下季度演进依据。
