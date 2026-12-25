---
title: '大租户分片键倾斜治理方案（灰度排障笔记 #82）'
canonical_id: alpha-core/082-shard-key-hot-canary-triage-082.md
note_type: adr
status: active
tags:
- sharding
- adr
- canary-triage
aliases:
- hash_salt_bucket 灰度排障笔记
- 架构 ADR r082
summary: 针对 svc-ledger 的架构 ADR场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-ledger` 的真实比例脱敏流量（`4800` QPS，持续 `30` 分钟），当 `tenant_shard_map` 逼近临界点时可稳定复现热点打散现象。

## 诊断指令与观察

```yaml
service: svc-ledger
peer: svc-order
probe_endpoint: 203.0.113.31
focus_key: hash_salt_bucket
guard_key: rebalance_rate
revision: r082
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `hash_salt_bucket` 的默认行为与跨分片查询限制边界预期不一致。
