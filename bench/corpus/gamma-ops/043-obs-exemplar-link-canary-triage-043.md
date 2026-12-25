---
title: '指标尖峰直达追踪链路关联配置（灰度排障笔记 #43）'
canonical_id: gamma-ops/043-obs-exemplar-link-canary-triage-043.md
note_type: guide
status: active
tags:
- opentelemetry
- metrics
- canary-triage
aliases:
- openmetrics_exemplar 灰度排障笔记
- 可观测性指标 r043
summary: 针对 dr-controller 的可观测性指标场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `dr-controller` 的真实比例脱敏流量（`4800` QPS，持续 `10` 分钟），当 `trace_id_label` 逼近临界点时可稳定复现采样率匹配现象。

## 诊断指令与观察

```yaml
service: dr-controller
peer: ci-builder
probe_endpoint: 203.0.113.31
focus_key: openmetrics_exemplar
guard_key: scrape_enabled
revision: r043
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `openmetrics_exemplar` 的默认行为与排障耗时缩短边界预期不一致。
