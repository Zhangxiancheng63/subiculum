---
title: '核心域六边形端口适配器分层（灰度排障笔记 #107）'
canonical_id: alpha-core/107-hexagonal-ports-canary-triage-107.md
note_type: adr
status: active
tags:
- architecture
- adr
- canary-triage
aliases:
- PortInterface 灰度排障笔记
- 架构 ADR r107
summary: 针对 svc-inventory 的架构 ADR场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-inventory` 的真实比例脱敏流量（`2600` QPS，持续 `30` 分钟），当 `StorageAdapter` 逼近临界点时可稳定复现单测替身解耦现象。

## 诊断指令与观察

```yaml
service: svc-inventory
peer: svc-ledger
probe_endpoint: 203.0.113.8
focus_key: PortInterface
guard_key: DomainEvent
revision: r107
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `PortInterface` 的默认行为与存储可替换边界预期不一致。
