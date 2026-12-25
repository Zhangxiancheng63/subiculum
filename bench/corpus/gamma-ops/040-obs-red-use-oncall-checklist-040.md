---
title: '服务层 RED 与资源层 USE 看板规范（值班处置清单 #40）'
canonical_id: gamma-ops/040-obs-red-use-oncall-checklist-040.md
note_type: reference
status: active
tags:
- observability
- metrics
- oncall-checklist
aliases:
- rate_errors_duration 值班处置清单
- 可观测性指标 r040
summary: 针对 k8s-scheduler 的可观测性指标场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `k8s-scheduler` 告警后先核对近 `10` 分钟错误率是否突破 `5.8%` 以及 `ci-builder` 是否有同步波动。
2. 检查运行时配置 `rate_errors_duration` 与 `utilization_sat_err` 是否在近期变更中偏离基线（参考编号 `r040`）。
3. 若判定受黄金信号覆盖或分层排障路径影响，立即按应急开关收敛 `golden_signals` 并记录示例节点 `203.0.113.31` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `707ms` 以上超过 `10` 分钟，升级至领域值班负责人协同排查统一单位命名。
