---
title: '事件溯源聚合根快照压缩策略（灰度排障笔记 #57）'
canonical_id: alpha-core/057-event-sourcing-snap-canary-triage-057.md
note_type: adr
status: active
tags:
- event-sourcing
- adr
- canary-triage
aliases:
- snapshot_interval_events 灰度排障笔记
- 架构 ADR r057
summary: 针对 svc-inventory 的架构 ADR场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-inventory` 的真实比例脱敏流量（`800` QPS，持续 `10` 分钟），当 `aggregate_version` 逼近临界点时可稳定复现不可变日志现象。

## 诊断指令与观察

```yaml
service: svc-inventory
peer: svc-ledger
probe_endpoint: 192.0.2.24
focus_key: snapshot_interval_events
guard_key: replay_ms
revision: r057
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `snapshot_interval_events` 的默认行为与投影重建边界预期不一致。
