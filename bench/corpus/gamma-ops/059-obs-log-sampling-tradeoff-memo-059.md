---
title: '高流量入口日志采样与脱敏策略（架构权衡纪要 #59）'
canonical_id: gamma-ops/059-obs-log-sampling-tradeoff-memo-059.md
note_type: adr
status: active
tags:
- logging
- security
- tradeoff-memo
aliases:
- error_log_100pct 架构权衡纪要
- 可观测性指标 r059
summary: 针对 k8s-scheduler 的可观测性指标场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `k8s-scheduler` 的可观测性指标重构时，评审组对比了两条路线：

- **方案甲（偏重 错误全量保留）**：主要依赖 `error_log_100pct` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `24ms`。
- **方案乙（偏重 磁盘写满防御）**：引入 `info_sample_rate` 与 `redact_keys` 异步协调，峰值抗压更好但需承担敏感字段掩码带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r059` 监控基线沉淀为下季度演进依据。
