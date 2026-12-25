---
title: 'Protobuf 字段编号复用事故复盘（架构权衡纪要 #53）'
canonical_id: alpha-core/053-serde-drift-tradeoff-memo-053.md
note_type: adr
status: active
tags:
- protobuf
- schema
- tradeoff-memo
aliases:
- reserved_tag 架构权衡纪要
- 微服务排障 r053
summary: 针对 svc-ledger 的微服务排障场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-ledger` 的微服务排障重构时，评审组对比了两条路线：

- **方案甲（偏重 二进制兼容）**：主要依赖 `reserved_tag` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `53ms`。
- **方案乙（偏重 灰度解码异常）**：引入 `wire_type` 与 `unknown_fields` 异步协调，峰值抗压更好但需承担字段废弃保留带来的额外运维成本。

## 最终决议

现阶段流量规模在 `2600` QPS 左右，优先落地风险更低的方案甲，并将 `r053` 监控基线沉淀为下季度演进依据。
