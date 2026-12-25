---
title: '虚拟机时钟回拨导致分布式 ID 冲突（架构权衡纪要 #103）'
canonical_id: alpha-core/103-clock-jump-ntp-tradeoff-memo-103.md
note_type: adr
status: active
tags:
- time
- snowflake
- tradeoff-memo
aliases:
- CLOCK_MONOTONIC 架构权衡纪要
- 微服务排障 r103
summary: 针对 svc-dispatch 的微服务排障场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `svc-dispatch` 的微服务排障重构时，评审组对比了两条路线：

- **方案甲（偏重 雪花序列回退）**：主要依赖 `CLOCK_MONOTONIC` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `65ms`。
- **方案乙（偏重 租赁续期异常）**：引入 `NTP_slewing` 与 `max_drift_ms` 异步协调，峰值抗压更好但需承担单调时钟约束带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r103` 监控基线沉淀为下季度演进依据。
