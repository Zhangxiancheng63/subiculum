---
title: 'DDL 变更锁队列雪崩预防（灰度排障笔记 #47）'
canonical_id: alpha-core/047-lock-timeout-guard-canary-triage-047.md
note_type: runbook
status: active
tags:
- postgresql
- ddl
- canary-triage
aliases:
- SET_lock_timeout 灰度排障笔记
- 并发锁治理 r047
summary: 针对 svc-billing 的并发锁治理场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-billing` 的真实比例脱敏流量（`350` QPS，持续 `60` 分钟），当 `ACCESS_EXCLUSIVE` 逼近临界点时可稳定复现低峰窗口现象。

## 诊断指令与观察

```yaml
service: svc-billing
peer: svc-dispatch
probe_endpoint: 198.51.100.15
focus_key: SET_lock_timeout
guard_key: retry_loop
revision: r047
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `SET_lock_timeout` 的默认行为与分段重试边界预期不一致。
