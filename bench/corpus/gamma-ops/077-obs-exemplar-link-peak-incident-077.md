---
title: '指标尖峰直达追踪链路关联配置（峰值异常复盘 #77）'
canonical_id: gamma-ops/077-obs-exemplar-link-peak-incident-077.md
note_type: postmortem
status: active
tags:
- opentelemetry
- metrics
- peak-incident
aliases:
- openmetrics_exemplar 峰值异常复盘
- 可观测性指标 r077
summary: 针对 k8s-scheduler 的可观测性指标场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `2600` QPS 的突发流量窗口内，`k8s-scheduler` 持续 `10` 分钟出现抖动，异常占比一度升至 `2.3%`，p99 耗时从 `33ms` 攀升至 `345ms`。

## 排查结论

根因集中在 `openmetrics_exemplar` 与 `trace_id_label` 配合失衡，引发了监控跳转 Trace；随后通过限制 `scrape_enabled` 并将可疑节点（示例 `192.0.2.24`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `openmetrics_exemplar` 的边界校验规则。
2. 对 `ci-builder` 同步更新降级开关，复测 p99 恢复至 `33ms`。
