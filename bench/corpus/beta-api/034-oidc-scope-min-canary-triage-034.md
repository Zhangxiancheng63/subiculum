---
title: '最小权限作用域拆分与审查（灰度排障笔记 #34）'
canonical_id: beta-api/034-oidc-scope-min-canary-triage-034.md
note_type: guide
status: active
tags:
- oauth2
- authz
- canary-triage
aliases:
- scope_claims 灰度排障笔记
- OAuth2与OIDC r034
summary: 针对 gw-partner 的OAuth2与OIDC场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `gw-partner` 的真实比例脱敏流量（`2600` QPS，持续 `15` 分钟），当 `audience_aud` 逼近临界点时可稳定复现受众校验现象。

## 诊断指令与观察

```yaml
service: gw-partner
peer: cache-shard
probe_endpoint: 192.0.2.24
focus_key: scope_claims
guard_key: least_privilege
revision: r034
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `scope_claims` 的默认行为与读写权限分离边界预期不一致。
