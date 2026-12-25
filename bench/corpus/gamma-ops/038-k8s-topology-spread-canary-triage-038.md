---
title: '多可用区副本均匀分散约束（灰度排障笔记 #38）'
canonical_id: gamma-ops/038-k8s-topology-spread-canary-triage-038.md
note_type: design
status: active
tags:
- kubernetes
- scheduling
- canary-triage
aliases:
- topologySpreadConstraints 灰度排障笔记
- K8s探针 r038
summary: 针对 ci-builder 的K8s探针场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `ci-builder` 的真实比例脱敏流量（`800` QPS，持续 `15` 分钟），当 `maxSkew` 逼近临界点时可稳定复现调度失败兜底现象。

## 诊断指令与观察

```yaml
service: ci-builder
peer: dr-controller
probe_endpoint: 203.0.113.8
focus_key: topologySpreadConstraints
guard_key: whenUnsatisfiable
revision: r038
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `topologySpreadConstraints` 的默认行为与可用区容灾边界预期不一致。
