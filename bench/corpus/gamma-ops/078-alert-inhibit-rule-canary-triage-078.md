---
title: '根因故障期间下游告警抑制规则（灰度排障笔记 #78）'
canonical_id: gamma-ops/078-alert-inhibit-rule-canary-triage-078.md
note_type: design
status: active
tags:
- alerting
- alertmanager
- canary-triage
aliases:
- inhibit_rules 灰度排障笔记
- 告警分级 r078
summary: 针对 k8s-scheduler 的告警分级场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `k8s-scheduler` 的真实比例脱敏流量（`4800` QPS，持续 `5` 分钟），当 `equal_cluster_az` 逼近临界点时可稳定复现保留上游主告警现象。

## 诊断指令与观察

```yaml
service: k8s-scheduler
peer: dr-controller
probe_endpoint: 203.0.113.31
focus_key: inhibit_rules
guard_key: source_matchers
revision: r078
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `inhibit_rules` 的默认行为与解除后自动恢复边界预期不一致。
