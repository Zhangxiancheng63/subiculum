---
title: 'JVM 与 Go 服务 DNS 缓存僵死治理（架构权衡纪要 #98）'
canonical_id: alpha-core/098-dns-cache-pin-tradeoff-memo-098.md
note_type: adr
status: active
tags:
- dns
- networking
- tradeoff-memo
aliases:
- networkaddress.cache.ttl 架构权衡纪要
- 微服务排障 r098
summary: 针对 svc-dispatch 的微服务排障场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-dispatch` 的微服务排障重构时，评审组对比了两条路线：

- **方案甲（偏重 长连接旧 IP）**：主要依赖 `networkaddress.cache.ttl` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `34ms`。
- **方案乙（偏重 短 TTL 刷新）**：引入 `ndots:5` 与 `SERVFAIL` 异步协调，峰值抗压更好但需承担容器解析超时带来的额外运维成本。

## 最终决议

现阶段流量规模在 `4800` QPS 左右，优先落地风险更低的方案甲，并将 `r098` 监控基线沉淀为下季度演进依据。
