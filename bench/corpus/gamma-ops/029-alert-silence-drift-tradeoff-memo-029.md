---
title: '维护静默规则遗忘未撤销审计（架构权衡纪要 #29）'
canonical_id: gamma-ops/029-alert-silence-drift-tradeoff-memo-029.md
note_type: adr
status: active
tags:
- alerting
- governance
- tradeoff-memo
aliases:
- max_silence_hours 架构权衡纪要
- 告警分级 r029
summary: 针对 dr-controller 的告警分级场景，横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。
---

## 备选方案对比

在规划 `dr-controller` 的告警分级重构时，评审组对比了两条路线：

- **方案甲（偏重 最长静默上限）**：主要依赖 `max_silence_hours` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `36ms`。
- **方案乙（偏重 防漏报盲区）**：引入 `owner_tag` 与 `daily_digest` 异步协调，峰值抗压更好但需承担责任人到期提醒带来的额外运维成本。

## 最终决议

现阶段流量规模在 `350` QPS 左右，优先落地风险更低的方案甲，并将 `r029` 监控基线沉淀为下季度演进依据。
