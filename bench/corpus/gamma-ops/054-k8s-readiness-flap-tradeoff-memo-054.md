---
title: '就绪探针阈值过敏感引发摘流抖动（架构权衡纪要 #54）'
canonical_id: gamma-ops/054-k8s-readiness-flap-tradeoff-memo-054.md
note_type: adr
status: active
tags:
- kubernetes
- probes
- tradeoff-memo
aliases:
- successThreshold 架构权衡纪要
- K8s探针 r054
summary: 针对 k8s-scheduler 的K8s探针场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `k8s-scheduler` 的K8s探针重构时，评审组对比了两条路线：

- **方案甲（偏重 瞬间毛刺误摘除）**：主要依赖 `successThreshold` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `47ms`。
- **方案乙（偏重 平滑收敛）**：引入 `failureThreshold` 与 `timeoutSeconds` 异步协调，峰值抗压更好但需承担Endpoints 频繁刷新带来的额外运维成本。

## 最终决议

现阶段流量规模在 `2600` QPS 左右，优先落地风险更低的方案甲，并将 `r054` 监控基线沉淀为下季度演进依据。
