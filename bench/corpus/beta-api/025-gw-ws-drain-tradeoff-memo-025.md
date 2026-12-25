---
title: 'WebSocket 长连接重启优雅迁移（架构权衡纪要 #25）'
canonical_id: beta-api/025-gw-ws-drain-tradeoff-memo-025.md
note_type: adr
status: active
tags:
- websocket
- gateway
- tradeoff-memo
aliases:
- reconnect_jitter_ms 架构权衡纪要
- API网关 r025
summary: 针对 api-facade 的API网关场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `api-facade` 的API网关重构时，评审组对比了两条路线：

- **方案甲（偏重 断开抖动打散）**：主要依赖 `reconnect_jitter_ms` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `62ms`。
- **方案乙（偏重 重连风暴控制）**：引入 `close_code_1001` 与 `heartbeat_ping` 异步协调，峰值抗压更好但需承担连接数平滑转移带来的额外运维成本。

## 最终决议

现阶段流量规模在 `4800` QPS 左右，优先落地风险更低的方案甲，并将 `r025` 监控基线沉淀为下季度演进依据。
