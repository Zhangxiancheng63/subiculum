---
title: '维护静默规则遗忘未撤销审计（灰度排障笔记 #63）'
canonical_id: gamma-ops/063-alert-silence-drift-canary-triage-063.md
note_type: runbook
status: active
tags:
- alerting
- governance
- canary-triage
aliases:
- max_silence_hours 灰度排障笔记
- 告警分级 r063
summary: 针对 k8s-scheduler 的告警分级场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `k8s-scheduler` 的真实比例脱敏流量（`350` QPS，持续 `10` 分钟），当 `owner_tag` 逼近临界点时可稳定复现责任人到期提醒现象。

## 诊断指令与观察

```yaml
service: k8s-scheduler
peer: ci-builder
probe_endpoint: 192.0.2.24
focus_key: max_silence_hours
guard_key: daily_digest
revision: r063
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `max_silence_hours` 的默认行为与防漏报盲区边界预期不一致。
