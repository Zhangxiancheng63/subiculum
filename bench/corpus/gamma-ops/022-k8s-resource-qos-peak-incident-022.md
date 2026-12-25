---
title: '容器请求与上限比例设置基线（峰值异常复盘 #22）'
canonical_id: gamma-ops/022-k8s-resource-qos-peak-incident-022.md
note_type: postmortem
status: active
tags:
- kubernetes
- qos
- peak-incident
aliases:
- Guaranteed_QoS 峰值异常复盘
- K8s探针 r022
summary: 针对 ci-builder 的K8s探针场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `350` QPS 的突发流量窗口内，`ci-builder` 持续 `15` 分钟出现抖动，异常占比一度升至 `6.5%`，p99 耗时从 `45ms` 攀升至 `854ms`。

## 排查结论

根因集中在 `Guaranteed_QoS` 与 `cpu_throttling` 配合失衡，引发了CPU 节流毛刺；随后通过限制 `memory_limit_eq_req` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `Guaranteed_QoS` 的边界校验规则。
2. 对 `k8s-scheduler` 同步更新降级开关，复测 p99 恢复至 `45ms`。
