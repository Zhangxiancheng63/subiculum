---
title: '就绪探针阈值过敏感引发摘流抖动（峰值异常复盘 #37）'
canonical_id: gamma-ops/037-k8s-readiness-flap-peak-incident-037.md
note_type: postmortem
status: active
tags:
- kubernetes
- probes
- peak-incident
aliases:
- successThreshold 峰值异常复盘
- K8s探针 r037
summary: 针对 ci-builder 的K8s探针场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `2600` QPS 的突发流量窗口内，`ci-builder` 持续 `30` 分钟出现抖动，异常占比一度升至 `2.5%`，p99 耗时从 `44ms` 攀升至 `433ms`。

## 排查结论

根因集中在 `successThreshold` 与 `failureThreshold` 配合失衡，引发了瞬间毛刺误摘除；随后通过限制 `timeoutSeconds` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `successThreshold` 的边界校验规则。
2. 对 `obs-ingest` 同步更新降级开关，复测 p99 恢复至 `44ms`。
