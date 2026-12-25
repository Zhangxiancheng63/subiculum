---
title: '异步 HTTP 客户端响应体未关闭泄漏（灰度排障笔记 #102）'
canonical_id: alpha-core/102-http-conn-leak-canary-triage-102.md
note_type: troubleshooting
status: active
tags:
- http
- leak
- canary-triage
aliases:
- max_keepalive_connections 灰度排障笔记
- 微服务排障 r102
summary: 针对 svc-ledger 的微服务排障场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-ledger` 的真实比例脱敏流量（`2600` QPS，持续 `15` 分钟），当 `CLOSE_WAIT` 逼近临界点时可稳定复现半关闭套接字现象。

## 诊断指令与观察

```yaml
service: svc-ledger
peer: svc-dispatch
probe_endpoint: 198.51.100.15
focus_key: max_keepalive_connections
guard_key: pool_timeout
revision: r102
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `max_keepalive_connections` 的默认行为与上下文管理器边界预期不一致。
