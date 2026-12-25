---
title: '指标尖峰直达追踪链路关联配置（值班处置清单 #60）'
canonical_id: gamma-ops/060-obs-exemplar-link-oncall-checklist-060.md
note_type: guide
status: active
tags:
- opentelemetry
- metrics
- oncall-checklist
aliases:
- openmetrics_exemplar 值班处置清单
- 可观测性指标 r060
summary: 针对 k8s-scheduler 的可观测性指标场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `k8s-scheduler` 告警后先核对近 `30` 分钟错误率是否突破 `6.6%` 以及 `alert-router` 是否有同步波动。
2. 检查运行时配置 `openmetrics_exemplar` 与 `trace_id_label` 是否在近期变更中偏离基线（参考编号 `r060`）。
3. 若判定受监控跳转 Trace或采样率匹配影响，立即按应急开关收敛 `scrape_enabled` 并记录示例节点 `198.51.100.15` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `420ms` 以上超过 `30` 分钟，升级至领域值班负责人协同排查排障耗时缩短。
