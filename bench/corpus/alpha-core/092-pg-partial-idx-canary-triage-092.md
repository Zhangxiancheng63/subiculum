---
title: '局部索引加速待处理任务队列（灰度排障笔记 #92）'
canonical_id: alpha-core/092-pg-partial-idx-canary-triage-092.md
note_type: guide
status: active
tags:
- postgresql
- index
- canary-triage
aliases:
- WHERE_status_pending 灰度排障笔记
- SQLite与PG调优 r092
summary: 针对 svc-dispatch 的SQLite与PG调优场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-dispatch` 的真实比例脱敏流量（`2600` QPS，持续 `10` 分钟），当 `idx_scan_count` 逼近临界点时可稳定复现冷热分离现象。

## 诊断指令与观察

```yaml
service: svc-dispatch
peer: svc-order
probe_endpoint: 198.51.100.42
focus_key: WHERE_status_pending
guard_key: index_size_kb
revision: r092
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `WHERE_status_pending` 的默认行为与查询计划匹配边界预期不一致。
