---
title: '生产镜像流量回放与隔离规范（灰度排障笔记 #24）'
canonical_id: beta-api/024-gw-shadow-traffic-canary-triage-024.md
note_type: design
status: active
tags:
- gateway
- testing
- canary-triage
aliases:
- mirror_percent 灰度排障笔记
- API网关 r024
summary: 针对 cache-shard 的API网关场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `cache-shard` 的真实比例脱敏流量（`350` QPS，持续 `10` 分钟），当 `discard_response` 逼近临界点时可稳定复现写副作用禁用现象。

## 诊断指令与观察

```yaml
service: cache-shard
peer: api-facade
probe_endpoint: 192.0.2.24
focus_key: mirror_percent
guard_key: pii_redaction
revision: r024
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `mirror_percent` 的默认行为与脱敏采样边界预期不一致。
