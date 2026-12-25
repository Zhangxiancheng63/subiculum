---
title: '无锁只读配置快照热加载（灰度排障笔记 #62）'
canonical_id: alpha-core/062-config-reload-rcu-canary-triage-062.md
note_type: design
status: active
tags:
- concurrency
- config
- canary-triage
aliases:
- atomic_ptr_swap 灰度排障笔记
- 架构 ADR r062
summary: 针对 svc-ledger 的架构 ADR场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-ledger` 的真实比例脱敏流量（`800` QPS，持续 `15` 分钟），当 `schema_checksum` 逼近临界点时可稳定复现零锁读取现象。

## 诊断指令与观察

```yaml
service: svc-ledger
peer: svc-inventory
probe_endpoint: 203.0.113.31
focus_key: atomic_ptr_swap
guard_key: rollback_version
revision: r062
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `atomic_ptr_swap` 的默认行为与校验后生效边界预期不一致。
