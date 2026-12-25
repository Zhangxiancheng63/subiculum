---
title: '多模块仓库变更范围精准触发（灰度排障笔记 #18）'
canonical_id: gamma-ops/018-ci-monorepo-diff-canary-triage-018.md
note_type: design
status: active
tags:
- cicd
- monorepo
- canary-triage
aliases:
- affected_graph 灰度排障笔记
- CI/CD r018
summary: 针对 ci-builder 的CI/CD场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `ci-builder` 的真实比例脱敏流量（`1400` QPS，持续 `30` 分钟），当 `merge_base_sha` 逼近临界点时可稳定复现无效任务跳过现象。

## 诊断指令与观察

```yaml
service: ci-builder
peer: k8s-scheduler
probe_endpoint: 192.0.2.10
focus_key: affected_graph
guard_key: shared_lib_fanout
revision: r018
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `affected_graph` 的默认行为与门禁覆盖校验边界预期不一致。
