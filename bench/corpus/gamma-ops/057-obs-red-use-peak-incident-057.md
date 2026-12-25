---
title: '服务层 RED 与资源层 USE 看板规范（峰值异常复盘 #57）'
canonical_id: gamma-ops/057-obs-red-use-peak-incident-057.md
note_type: postmortem
status: active
tags:
- observability
- metrics
- peak-incident
aliases:
- rate_errors_duration 峰值异常复盘
- 可观测性指标 r057
summary: 针对 k8s-scheduler 的可观测性指标场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `4800` QPS 的突发流量窗口内，`k8s-scheduler` 持续 `15` 分钟出现抖动，异常占比一度升至 `7.0%`，p99 耗时从 `40ms` 攀升至 `554ms`。

## 排查结论

根因集中在 `rate_errors_duration` 与 `utilization_sat_err` 配合失衡，引发了黄金信号覆盖；随后通过限制 `golden_signals` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `rate_errors_duration` 的边界校验规则。
2. 对 `ci-builder` 同步更新降级开关，复测 p99 恢复至 `40ms`。
