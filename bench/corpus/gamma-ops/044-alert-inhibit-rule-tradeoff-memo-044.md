---
title: '根因故障期间下游告警抑制规则（架构权衡纪要 #44）'
canonical_id: gamma-ops/044-alert-inhibit-rule-tradeoff-memo-044.md
note_type: adr
status: active
tags:
- alerting
- alertmanager
- tradeoff-memo
aliases:
- inhibit_rules 架构权衡纪要
- 告警分级 r044
summary: 针对 alert-router 的告警分级场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `alert-router` 的告警分级重构时，评审组对比了两条路线：

- **方案甲（偏重 告警风暴压制）**：主要依赖 `inhibit_rules` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `33ms`。
- **方案乙（偏重 解除后自动恢复）**：引入 `equal_cluster_az` 与 `source_matchers` 异步协调，峰值抗压更好但需承担保留上游主告警带来的额外运维成本。

## 最终决议

现阶段流量规模在 `4800` QPS 左右，优先落地风险更低的方案甲，并将 `r044` 监控基线沉淀为下季度演进依据。
