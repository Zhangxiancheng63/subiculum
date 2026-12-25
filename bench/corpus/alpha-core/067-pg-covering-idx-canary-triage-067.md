---
title: '覆盖索引消除回表随机读（灰度排障笔记 #67）'
canonical_id: alpha-core/067-pg-covering-idx-canary-triage-067.md
note_type: guide
status: active
tags:
- postgresql
- index
- canary-triage
aliases:
- INCLUDE_columns 灰度排障笔记
- SQLite与PG调优 r067
summary: 针对 svc-billing 的SQLite与PG调优场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-billing` 的真实比例脱敏流量（`1400` QPS，持续 `5` 分钟），当 `index_only_scan` 逼近临界点时可稳定复现可见性映射现象。

## 诊断指令与观察

```yaml
service: svc-billing
peer: svc-ledger
probe_endpoint: 203.0.113.31
focus_key: INCLUDE_columns
guard_key: visibility_map
revision: r067
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `INCLUDE_columns` 的默认行为与写入维护成本边界预期不一致。
