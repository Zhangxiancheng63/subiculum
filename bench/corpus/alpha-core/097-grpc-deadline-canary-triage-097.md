---
title: 'gRPC 上下文截止时间传递排查（灰度排障笔记 #97）'
canonical_id: alpha-core/097-grpc-deadline-canary-triage-097.md
note_type: troubleshooting
status: active
tags:
- grpc
- timeout
- canary-triage
aliases:
- grpc-timeout 灰度排障笔记
- 微服务排障 r097
summary: 针对 svc-dispatch 的微服务排障场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-dispatch` 的真实比例脱敏流量（`4800` QPS，持续 `30` 分钟），当 `DEADLINE_EXCEEDED` 逼近临界点时可稳定复现跨服务透传现象。

## 诊断指令与观察

```yaml
service: svc-dispatch
peer: svc-inventory
probe_endpoint: 192.0.2.24
focus_key: grpc-timeout
guard_key: context.WithTimeout
revision: r097
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `grpc-timeout` 的默认行为与僵尸查询清理边界预期不一致。
