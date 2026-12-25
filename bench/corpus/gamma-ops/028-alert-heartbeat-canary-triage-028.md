---
title: '监控管道自身死人开关巡检（灰度排障笔记 #28）'
canonical_id: gamma-ops/028-alert-heartbeat-canary-triage-028.md
note_type: runbook
status: active
tags:
- alerting
- reliability
- canary-triage
aliases:
- watchdog_heartbeat 灰度排障笔记
- 告警分级 r028
summary: 针对 alert-router 的告警分级场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `alert-router` 的真实比例脱敏流量（`4800` QPS，持续 `60` 分钟），当 `missing_ping_s` 逼近临界点时可稳定复现带外独立通道现象。

## 诊断指令与观察

```yaml
service: alert-router
peer: k8s-scheduler
probe_endpoint: 192.0.2.24
focus_key: watchdog_heartbeat
guard_key: out_of_band_notify
revision: r028
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `watchdog_heartbeat` 的默认行为与定时端到端校验边界预期不一致。
