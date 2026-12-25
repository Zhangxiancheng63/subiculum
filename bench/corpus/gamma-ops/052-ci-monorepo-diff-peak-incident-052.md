---
title: '多模块仓库变更范围精准触发（峰值异常复盘 #52）'
canonical_id: gamma-ops/052-ci-monorepo-diff-peak-incident-052.md
note_type: postmortem
status: active
tags:
- cicd
- monorepo
- peak-incident
aliases:
- affected_graph 峰值异常复盘
- CI/CD r052
summary: 针对 ci-builder 的CI/CD场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `4800` QPS 的突发流量窗口内，`ci-builder` 持续 `5` 分钟出现抖动，异常占比一度升至 `6.3%`，p99 耗时从 `49ms` 攀升至 `814ms`。

## 排查结论

根因集中在 `affected_graph` 与 `merge_base_sha` 配合失衡，引发了公共库变更全跑；随后通过限制 `shared_lib_fanout` 并将可疑节点（示例 `192.0.2.10`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `affected_graph` 的边界校验规则。
2. 对 `obs-ingest` 同步更新降级开关，复测 p99 恢复至 `49ms`。
