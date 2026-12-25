---
title: '多可用区副本均匀分散约束（峰值异常复盘 #72）'
canonical_id: gamma-ops/072-k8s-topology-spread-peak-incident-072.md
note_type: postmortem
status: active
tags:
- kubernetes
- scheduling
- peak-incident
aliases:
- topologySpreadConstraints 峰值异常复盘
- K8s探针 r072
summary: 针对 dr-controller 的K8s探针场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `4800` QPS 的突发流量窗口内，`dr-controller` 持续 `15` 分钟出现抖动，异常占比一度升至 `7.7%`，p99 耗时从 `47ms` 攀升至 `422ms`。

## 排查结论

根因集中在 `topologySpreadConstraints` 与 `maxSkew` 配合失衡，引发了防单区过集中；随后通过限制 `whenUnsatisfiable` 并将可疑节点（示例 `192.0.2.10`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `topologySpreadConstraints` 的边界校验规则。
2. 对 `ci-builder` 同步更新降级开关，复测 p99 恢复至 `47ms`。
