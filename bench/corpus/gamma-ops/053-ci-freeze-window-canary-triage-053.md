---
title: '大促封网窗口变更例外审批流（灰度排障笔记 #53）'
canonical_id: gamma-ops/053-ci-freeze-window-canary-triage-053.md
note_type: runbook
status: active
tags:
- cicd
- governance
- canary-triage
aliases:
- freeze_override_flag 灰度排障笔记
- CI/CD r053
summary: 针对 ci-builder 的CI/CD场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `ci-builder` 的真实比例脱敏流量（`350` QPS，持续 `10` 分钟），当 `rollback_plan_id` 逼近临界点时可稳定复现双人复核现象。

## 诊断指令与观察

```yaml
service: ci-builder
peer: alert-router
probe_endpoint: 198.51.100.42
focus_key: freeze_override_flag
guard_key: two_person_review
revision: r053
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `freeze_override_flag` 的默认行为与事后补录复盘边界预期不一致。
