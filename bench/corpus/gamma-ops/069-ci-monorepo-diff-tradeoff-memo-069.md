---
title: '多模块仓库变更范围精准触发（架构权衡纪要 #69）'
canonical_id: gamma-ops/069-ci-monorepo-diff-tradeoff-memo-069.md
note_type: adr
status: active
tags:
- cicd
- monorepo
- tradeoff-memo
aliases:
- affected_graph 架构权衡纪要
- CI/CD r069
summary: 针对 obs-ingest 的CI/CD场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `obs-ingest` 的CI/CD重构时，评审组对比了两条路线：

- **方案甲（偏重 公共库变更全跑）**：主要依赖 `affected_graph` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `32ms`。
- **方案乙（偏重 门禁覆盖校验）**：引入 `merge_base_sha` 与 `shared_lib_fanout` 异步协调，峰值抗压更好但需承担无效任务跳过带来的额外运维成本。

## 最终决议

现阶段流量规模在 `1400` QPS 左右，优先落地风险更低的方案甲，并将 `r069` 监控基线沉淀为下季度演进依据。
