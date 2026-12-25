---
title: '延迟直方图桶边界误差修正（架构权衡纪要 #24）'
canonical_id: gamma-ops/024-obs-hist-buckets-tradeoff-memo-024.md
note_type: adr
status: active
tags:
- prometheus
- latency
- tradeoff-memo
aliases:
- le_buckets_ms 架构权衡纪要
- 可观测性指标 r024
summary: 针对 dr-controller 的可观测性指标场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `dr-controller` 的可观测性指标重构时，评审组对比了两条路线：

- **方案甲（偏重 线性插值失真）**：主要依赖 `le_buckets_ms` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `53ms`。
- **方案乙（偏重 基数与精度权衡）**：引入 `histogram_quantile` 与 `native_histogram` 异步协调，峰值抗压更好但需承担SLO 阈值对齐带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r024` 监控基线沉淀为下季度演进依据。
