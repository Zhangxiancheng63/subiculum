---
title: '业务线程池队列堆积诊断（灰度排障笔记 #27）'
canonical_id: alpha-core/027-threadpool-queue-canary-triage-027.md
note_type: troubleshooting
status: active
tags:
- concurrency
- pool
- canary-triage
aliases:
- max_worker_threads 灰度排障笔记
- 微服务排障 r027
summary: 针对 svc-dispatch 的微服务排障场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-dispatch` 的真实比例脱敏流量（`800` QPS，持续 `5` 分钟），当 `queue_capacity` 逼近临界点时可稳定复现阻塞 IO 隔离现象。

## 诊断指令与观察

```yaml
service: svc-dispatch
peer: svc-ledger
probe_endpoint: 203.0.113.31
focus_key: max_worker_threads
guard_key: RejectedExecution
revision: r027
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `max_worker_threads` 的默认行为与核心线程饥饿边界预期不一致。
