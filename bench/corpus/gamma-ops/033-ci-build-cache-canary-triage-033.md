---
title: '构建流水线分层缓存命中率优化（灰度排障笔记 #33）'
canonical_id: gamma-ops/033-ci-build-cache-canary-triage-033.md
note_type: guide
status: active
tags:
- cicd
- build
- canary-triage
aliases:
- cache_key_lockhash 灰度排障笔记
- CI/CD r033
summary: 针对 dr-controller 的CI/CD场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `dr-controller` 的真实比例脱敏流量（`2600` QPS，持续 `30` 分钟），当 `remote_cache_ro` 逼近临界点时可稳定复现缓存投毒防范现象。

## 诊断指令与观察

```yaml
service: dr-controller
peer: k8s-scheduler
probe_endpoint: 192.0.2.24
focus_key: cache_key_lockhash
guard_key: layer_reuse_pct
revision: r033
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `cache_key_lockhash` 的默认行为与构建时长压缩边界预期不一致。
