---
title: '长业务编排拆解短事务指南（灰度排障笔记 #42）'
canonical_id: alpha-core/042-local-tx-boundary-canary-triage-042.md
note_type: guide
status: active
tags:
- transaction
- design
- canary-triage
aliases:
- tx_duration_ms 灰度排障笔记
- 分布式事务 r042
summary: 针对 svc-inventory 的分布式事务场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-inventory` 的真实比例脱敏流量（`800` QPS，持续 `60` 分钟），当 `outbox_step` 逼近临界点时可稳定复现状态机持久化现象。

## 诊断指令与观察

```yaml
service: svc-inventory
peer: svc-billing
probe_endpoint: 203.0.113.8
focus_key: tx_duration_ms
guard_key: async_worker
revision: r042
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `tx_duration_ms` 的默认行为与失败可恢复边界预期不一致。
