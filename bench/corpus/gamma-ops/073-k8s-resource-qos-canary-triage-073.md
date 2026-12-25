---
title: '容器请求与上限比例设置基线（灰度排障笔记 #73）'
canonical_id: gamma-ops/073-k8s-resource-qos-canary-triage-073.md
note_type: reference
status: active
tags:
- kubernetes
- qos
- canary-triage
aliases:
- Guaranteed_QoS 灰度排障笔记
- K8s探针 r073
summary: 针对 k8s-scheduler 的K8s探针场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `k8s-scheduler` 的真实比例脱敏流量（`1400` QPS，持续 `10` 分钟），当 `cpu_throttling` 逼近临界点时可稳定复现驱逐优先级现象。

## 诊断指令与观察

```yaml
service: k8s-scheduler
peer: alert-router
probe_endpoint: 192.0.2.24
focus_key: Guaranteed_QoS
guard_key: memory_limit_eq_req
revision: r073
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `Guaranteed_QoS` 的默认行为与内存不超卖边界预期不一致。
