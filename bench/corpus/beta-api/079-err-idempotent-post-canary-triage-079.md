---
title: '异步创建接口 202 接受态契约（灰度排障笔记 #79）'
canonical_id: beta-api/079-err-idempotent-post-canary-triage-079.md
note_type: reference
status: active
tags:
- api-contract
- async
- canary-triage
aliases:
- HTTP_202_Accepted 灰度排障笔记
- 错误码与契约 r079
summary: 针对 cache-shard 的错误码与契约场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `cache-shard` 的真实比例脱敏流量（`4800` QPS，持续 `5` 分钟），当 `Location_status_url` 逼近临界点时可稳定复现状态机轮询现象。

## 诊断指令与观察

```yaml
service: cache-shard
peer: iam-broker
probe_endpoint: 192.0.2.24
focus_key: HTTP_202_Accepted
guard_key: poll_after_ms
revision: r079
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `HTTP_202_Accepted` 的默认行为与取消接口幂等边界预期不一致。
