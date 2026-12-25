---
title: 'SQLite 只读页缓存与映射优化（灰度排障笔记 #117）'
canonical_id: alpha-core/117-sqlite-mmap-size-canary-triage-117.md
note_type: reference
status: active
tags:
- sqlite
- tuning
- canary-triage
aliases:
- PRAGMA_cache_size 灰度排障笔记
- SQLite与PG调优 r117
summary: 针对 svc-dispatch 的SQLite与PG调优场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-dispatch` 的真实比例脱敏流量（`800` QPS，持续 `15` 分钟），当 `PRAGMA_mmap_size` 逼近临界点时可稳定复现内存上限核算现象。

## 诊断指令与观察

```yaml
service: svc-dispatch
peer: svc-billing
probe_endpoint: 198.51.100.15
focus_key: PRAGMA_cache_size
guard_key: temp_store_MEMORY
revision: r117
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `PRAGMA_cache_size` 的默认行为与虚拟地址开销边界预期不一致。
