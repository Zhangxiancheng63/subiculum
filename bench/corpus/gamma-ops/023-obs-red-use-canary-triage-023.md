---
title: '服务层 RED 与资源层 USE 看板规范（灰度排障笔记 #23）'
canonical_id: gamma-ops/023-obs-red-use-canary-triage-023.md
note_type: reference
status: active
tags:
- observability
- metrics
- canary-triage
aliases:
- rate_errors_duration 灰度排障笔记
- 可观测性指标 r023
summary: 针对 dr-controller 的可观测性指标场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `dr-controller` 的真实比例脱敏流量（`4800` QPS，持续 `15` 分钟），当 `utilization_sat_err` 逼近临界点时可稳定复现分层排障路径现象。

## 诊断指令与观察

```yaml
service: dr-controller
peer: obs-ingest
probe_endpoint: 192.0.2.10
focus_key: rate_errors_duration
guard_key: golden_signals
revision: r023
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `rate_errors_duration` 的默认行为与统一单位命名边界预期不一致。
