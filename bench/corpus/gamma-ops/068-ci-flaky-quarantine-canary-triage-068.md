---
title: '不稳定测试自动隔离与修复 SLA（灰度排障笔记 #68）'
canonical_id: gamma-ops/068-ci-flaky-quarantine-canary-triage-068.md
note_type: guide
status: active
tags:
- cicd
- testing
- canary-triage
aliases:
- flaky_retry_budget 灰度排障笔记
- CI/CD r068
summary: 针对 obs-ingest 的CI/CD场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `obs-ingest` 的真实比例脱敏流量（`350` QPS，持续 `60` 分钟），当 `quarantine_label` 逼近临界点时可稳定复现时间依赖消除现象。

## 诊断指令与观察

```yaml
service: obs-ingest
peer: alert-router
probe_endpoint: 198.51.100.42
focus_key: flaky_retry_budget
guard_key: seed_repro
revision: r068
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `flaky_retry_budget` 的默认行为与随机种子复现边界预期不一致。
