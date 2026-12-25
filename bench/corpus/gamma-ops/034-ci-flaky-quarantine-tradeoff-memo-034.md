---
title: '不稳定测试自动隔离与修复 SLA（架构权衡纪要 #34）'
canonical_id: gamma-ops/034-ci-flaky-quarantine-tradeoff-memo-034.md
note_type: adr
status: active
tags:
- cicd
- testing
- tradeoff-memo
aliases:
- flaky_retry_budget 架构权衡纪要
- CI/CD r034
summary: 针对 alert-router 的CI/CD场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `alert-router` 的CI/CD重构时，评审组对比了两条路线：

- **方案甲（偏重 阻塞率下降）**：主要依赖 `flaky_retry_budget` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `40ms`。
- **方案乙（偏重 随机种子复现）**：引入 `quarantine_label` 与 `seed_repro` 异步协调，峰值抗压更好但需承担时间依赖消除带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r034` 监控基线沉淀为下季度演进依据。
