---
title: '活动峰值系数与全链路压测模型（架构权衡纪要 #64）'
canonical_id: gamma-ops/064-cap-qps-factor-tradeoff-memo-064.md
note_type: adr
status: active
tags:
- capacity
- load-test
- tradeoff-memo
aliases:
- peak_multiplier 架构权衡纪要
- 容量估算与灾备 r064
summary: 针对 k8s-scheduler 的容量估算与灾备场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `k8s-scheduler` 的容量估算与灾备重构时，评审组对比了两条路线：

- **方案甲（偏重 读多写少建模）**：主要依赖 `peak_multiplier` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `52ms`。
- **方案乙（偏重 渐进升压曲线）**：引入 `read_write_ratio` 与 `headroom_30pct` 异步协调，峰值抗压更好但需承担依赖余量核对带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r064` 监控基线沉淀为下季度演进依据。
