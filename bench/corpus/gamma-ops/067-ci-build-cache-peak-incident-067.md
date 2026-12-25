---
title: '构建流水线分层缓存命中率优化（峰值异常复盘 #67）'
canonical_id: gamma-ops/067-ci-build-cache-peak-incident-067.md
note_type: postmortem
status: active
tags:
- cicd
- build
- peak-incident
aliases:
- cache_key_lockhash 峰值异常复盘
- CI/CD r067
summary: 针对 ci-builder 的CI/CD场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `4800` QPS 的突发流量窗口内，`ci-builder` 持续 `15` 分钟出现抖动，异常占比一度升至 `3.1%`，p99 耗时从 `40ms` 攀升至 `720ms`。

## 排查结论

根因集中在 `cache_key_lockhash` 与 `remote_cache_ro` 配合失衡，引发了依赖与源码解耦；随后通过限制 `layer_reuse_pct` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `cache_key_lockhash` 的边界校验规则。
2. 对 `alert-router` 同步更新降级开关，复测 p99 恢复至 `40ms`。
