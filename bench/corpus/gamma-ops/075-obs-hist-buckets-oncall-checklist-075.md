---
title: '延迟直方图桶边界误差修正（值班处置清单 #75）'
canonical_id: gamma-ops/075-obs-hist-buckets-oncall-checklist-075.md
note_type: guide
status: active
tags:
- prometheus
- latency
- oncall-checklist
aliases:
- le_buckets_ms 值班处置清单
- 可观测性指标 r075
summary: 针对 dr-controller 的可观测性指标场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `dr-controller` 告警后先核对近 `15` 分钟错误率是否突破 `6.6%` 以及 `k8s-scheduler` 是否有同步波动。
2. 检查运行时配置 `le_buckets_ms` 与 `histogram_quantile` 是否在近期变更中偏离基线（参考编号 `r075`）。
3. 若判定受线性插值失真或SLO 阈值对齐影响，立即按应急开关收敛 `native_histogram` 并记录示例节点 `203.0.113.8` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `407ms` 以上超过 `15` 分钟，升级至领域值班负责人协同排查基数与精度权衡。
