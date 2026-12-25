---
title: '多从库读写路由与延迟剔除（灰度排障笔记 #37）'
canonical_id: alpha-core/037-read-replica-route-canary-triage-037.md
note_type: design
status: active
tags:
- postgresql
- replica
- canary-triage
aliases:
- max_replay_lag_ms 灰度排障笔记
- 架构 ADR r037
summary: 针对 svc-dispatch 的架构 ADR场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-dispatch` 的真实比例脱敏流量（`4800` QPS，持续 `60` 分钟），当 `pg_last_xact_replay_timestamp` 逼近临界点时可稳定复现强一致回源现象。

## 诊断指令与观察

```yaml
service: svc-dispatch
peer: svc-order
probe_endpoint: 203.0.113.8
focus_key: max_replay_lag_ms
guard_key: read_after_write
revision: r037
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `max_replay_lag_ms` 的默认行为与负载均衡权重边界预期不一致。
