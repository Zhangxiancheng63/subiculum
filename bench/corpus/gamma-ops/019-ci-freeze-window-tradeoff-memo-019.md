---
title: '大促封网窗口变更例外审批流（架构权衡纪要 #19）'
canonical_id: gamma-ops/019-ci-freeze-window-tradeoff-memo-019.md
note_type: adr
status: active
tags:
- cicd
- governance
- tradeoff-memo
aliases:
- freeze_override_flag 架构权衡纪要
- CI/CD r019
summary: 针对 k8s-scheduler 的CI/CD场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `k8s-scheduler` 的CI/CD重构时，评审组对比了两条路线：

- **方案甲（偏重 紧急热修通道）**：主要依赖 `freeze_override_flag` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `49ms`。
- **方案乙（偏重 事后补录复盘）**：引入 `rollback_plan_id` 与 `two_person_review` 异步协调，峰值抗压更好但需承担双人复核带来的额外运维成本。

## 最终决议

现阶段流量规模在 `4800` QPS 左右，优先落地风险更低的方案甲，并将 `r019` 监控基线沉淀为下季度演进依据。
