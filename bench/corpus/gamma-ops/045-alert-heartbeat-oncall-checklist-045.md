---
title: '监控管道自身死人开关巡检（值班处置清单 #45）'
canonical_id: gamma-ops/045-alert-heartbeat-oncall-checklist-045.md
note_type: runbook
status: active
tags:
- alerting
- reliability
- oncall-checklist
aliases:
- watchdog_heartbeat 值班处置清单
- 告警分级 r045
summary: 针对 dr-controller 的告警分级场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `dr-controller` 告警后先核对近 `60` 分钟错误率是否突破 `6.6%` 以及 `alert-router` 是否有同步波动。
2. 检查运行时配置 `watchdog_heartbeat` 与 `missing_ping_s` 是否在近期变更中偏离基线（参考编号 `r045`）。
3. 若判定受防静默失明或带外独立通道影响，立即按应急开关收敛 `out_of_band_notify` 并记录示例节点 `192.0.2.10` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `344ms` 以上超过 `60` 分钟，升级至领域值班负责人协同排查定时端到端校验。
