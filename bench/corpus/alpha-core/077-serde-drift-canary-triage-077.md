---
title: 'Protobuf 字段编号复用事故复盘（灰度排障笔记 #77）'
canonical_id: alpha-core/077-serde-drift-canary-triage-077.md
note_type: postmortem
status: active
tags:
- protobuf
- schema
- canary-triage
aliases:
- reserved_tag 灰度排障笔记
- 微服务排障 r077
summary: 针对 svc-ledger 的微服务排障场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-ledger` 的真实比例脱敏流量（`350` QPS，持续 `30` 分钟），当 `wire_type` 逼近临界点时可稳定复现字段废弃保留现象。

## 诊断指令与观察

```yaml
service: svc-ledger
peer: svc-inventory
probe_endpoint: 203.0.113.31
focus_key: reserved_tag
guard_key: unknown_fields
revision: r077
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `reserved_tag` 的默认行为与灰度解码异常边界预期不一致。
