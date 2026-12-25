---
title: '异步 HTTP 客户端响应体未关闭泄漏（架构权衡纪要 #78）'
canonical_id: alpha-core/078-http-conn-leak-tradeoff-memo-078.md
note_type: adr
status: active
tags:
- http
- leak
- tradeoff-memo
aliases:
- max_keepalive_connections 架构权衡纪要
- 微服务排障 r078
summary: 针对 svc-order 的微服务排障场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-order` 的微服务排障重构时，评审组对比了两条路线：

- **方案甲（偏重 连接无法归还）**：主要依赖 `max_keepalive_connections` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `24ms`。
- **方案乙（偏重 上下文管理器）**：引入 `CLOSE_WAIT` 与 `pool_timeout` 异步协调，峰值抗压更好但需承担半关闭套接字带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r078` 监控基线沉淀为下季度演进依据。
