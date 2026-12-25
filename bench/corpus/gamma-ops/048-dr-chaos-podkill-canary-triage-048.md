---
title: '非工作时段实例故障注入演练（灰度排障笔记 #48）'
canonical_id: gamma-ops/048-dr-chaos-podkill-canary-triage-048.md
note_type: runbook
status: active
tags:
- chaos
- resilience
- canary-triage
aliases:
- blast_radius_pct 灰度排障笔记
- 容量估算与灾备 r048
summary: 针对 ci-builder 的容量估算与灾备场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `ci-builder` 的真实比例脱敏流量（`350` QPS，持续 `60` 分钟），当 `abort_slo_hook` 逼近临界点时可稳定复现自动熔断中止现象。

## 诊断指令与观察

```yaml
service: ci-builder
peer: obs-ingest
probe_endpoint: 192.0.2.10
focus_key: blast_radius_pct
guard_key: steady_state_check
revision: r048
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `blast_radius_pct` 的默认行为与演练窗口报备边界预期不一致。
