---
title: '定时任务会话级咨询锁防重（灰度排障笔记 #87）'
canonical_id: alpha-core/087-advisory-lock-job-canary-triage-087.md
note_type: guide
status: active
tags:
- postgresql
- locking
- canary-triage
aliases:
- pg_try_advisory_lock 灰度排障笔记
- 分布式事务 r087
summary: 针对 svc-billing 的分布式事务场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-billing` 的真实比例脱敏流量（`1400` QPS，持续 `15` 分钟），当 `lock_key_bigint` 逼近临界点时可稳定复现断连自动释放现象。

## 诊断指令与观察

```yaml
service: svc-billing
peer: svc-dispatch
probe_endpoint: 198.51.100.42
focus_key: pg_try_advisory_lock
guard_key: session_scope
revision: r087
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `pg_try_advisory_lock` 的默认行为与事务级与会话级边界预期不一致。
