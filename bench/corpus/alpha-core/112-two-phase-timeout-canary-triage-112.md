---
title: '协调者崩溃后事务状态决议（灰度排障笔记 #112）'
canonical_id: alpha-core/112-two-phase-timeout-canary-triage-112.md
note_type: design
status: active
tags:
- 2pc
- distributed-tx
- canary-triage
aliases:
- prepare_state 灰度排障笔记
- 分布式事务 r112
summary: 针对 svc-ledger 的分布式事务场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-ledger` 的真实比例脱敏流量（`800` QPS，持续 `10` 分钟），当 `coordinator_wal` 逼近临界点时可稳定复现日志先写现象。

## 诊断指令与观察

```yaml
service: svc-ledger
peer: svc-dispatch
probe_endpoint: 198.51.100.15
focus_key: prepare_state
guard_key: heuristic_abort
revision: r112
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `prepare_state` 的默认行为与人工介入风险边界预期不一致。
