---
title: '服务层 RED 与资源层 USE 看板规范（架构权衡纪要 #74）'
canonical_id: gamma-ops/074-obs-red-use-tradeoff-memo-074.md
note_type: adr
status: active
tags:
- observability
- metrics
- tradeoff-memo
aliases:
- rate_errors_duration 架构权衡纪要
- 可观测性指标 r074
summary: 针对 k8s-scheduler 的可观测性指标场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `k8s-scheduler` 的可观测性指标重构时，评审组对比了两条路线：

- **方案甲（偏重 黄金信号覆盖）**：主要依赖 `rate_errors_duration` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `42ms`。
- **方案乙（偏重 统一单位命名）**：引入 `utilization_sat_err` 与 `golden_signals` 异步协调，峰值抗压更好但需承担分层排障路径带来的额外运维成本。

## 最终决议

现阶段流量规模在 `350` QPS 左右，优先落地风险更低的方案甲，并将 `r074` 监控基线沉淀为下季度演进依据。
