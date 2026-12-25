---
title: '容器堆外内存缓慢泄漏排查（灰度排障笔记 #52）'
canonical_id: alpha-core/052-oom-native-mem-canary-triage-052.md
note_type: troubleshooting
status: active
tags:
- memory
- oom
- canary-triage
aliases:
- direct_memory_limit 灰度排障笔记
- 微服务排障 r052
summary: 针对 svc-ledger 的微服务排障场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-ledger` 的真实比例脱敏流量（`2600` QPS，持续 `15` 分钟），当 `RSS_bytes` 逼近临界点时可稳定复现cgroup OOMKill现象。

## 诊断指令与观察

```yaml
service: svc-ledger
peer: svc-inventory
probe_endpoint: 192.0.2.10
focus_key: direct_memory_limit
guard_key: jemalloc_prof
revision: r052
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `direct_memory_limit` 的默认行为与页表碎片边界预期不一致。
