---
title: '监控管道自身死人开关巡检（架构权衡纪要 #79）'
canonical_id: gamma-ops/079-alert-heartbeat-tradeoff-memo-079.md
note_type: adr
status: active
tags:
- alerting
- reliability
- tradeoff-memo
aliases:
- watchdog_heartbeat 架构权衡纪要
- 告警分级 r079
summary: 针对 dr-controller 的告警分级场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `dr-controller` 的告警分级重构时，评审组对比了两条路线：

- **方案甲（偏重 防静默失明）**：主要依赖 `watchdog_heartbeat` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `56ms`。
- **方案乙（偏重 定时端到端校验）**：引入 `missing_ping_s` 与 `out_of_band_notify` 异步协调，峰值抗压更好但需承担带外独立通道带来的额外运维成本。

## 最终决议

现阶段流量规模在 `800` QPS 左右，优先落地风险更低的方案甲，并将 `r079` 监控基线沉淀为下季度演进依据。
