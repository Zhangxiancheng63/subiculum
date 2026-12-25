---
title: '延迟直方图桶边界误差修正（灰度排障笔记 #58）'
canonical_id: gamma-ops/058-obs-hist-buckets-canary-triage-058.md
note_type: guide
status: active
tags:
- prometheus
- latency
- canary-triage
aliases:
- le_buckets_ms 灰度排障笔记
- 可观测性指标 r058
summary: 针对 obs-ingest 的可观测性指标场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `obs-ingest` 的真实比例脱敏流量（`4800` QPS，持续 `15` 分钟），当 `histogram_quantile` 逼近临界点时可稳定复现SLO 阈值对齐现象。

## 诊断指令与观察

```yaml
service: obs-ingest
peer: k8s-scheduler
probe_endpoint: 192.0.2.24
focus_key: le_buckets_ms
guard_key: native_histogram
revision: r058
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `le_buckets_ms` 的默认行为与基数与精度权衡边界预期不一致。
