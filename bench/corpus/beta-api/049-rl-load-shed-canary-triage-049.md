---
title: '过载保护分级丢包与优先级队列（灰度排障笔记 #49）'
canonical_id: beta-api/049-rl-load-shed-canary-triage-049.md
note_type: design
status: active
tags:
- resilience
- overload
- canary-triage
aliases:
- priority_tier 灰度排障笔记
- 限流熔断 r049
summary: 针对 gw-partner 的限流熔断场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `gw-partner` 的真实比例脱敏流量（`1400` QPS，持续 `5` 分钟），当 `queue_age_ms` 逼近临界点时可稳定复现边缘异步先降级现象。

## 诊断指令与观察

```yaml
service: gw-partner
peer: api-facade
probe_endpoint: 203.0.113.8
focus_key: priority_tier
guard_key: HTTP_503_shed
revision: r049
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `priority_tier` 的默认行为与队列寿命丢弃边界预期不一致。
