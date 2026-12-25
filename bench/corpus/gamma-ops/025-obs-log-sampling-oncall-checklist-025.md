---
title: '高流量入口日志采样与脱敏策略（值班处置清单 #25）'
canonical_id: gamma-ops/025-obs-log-sampling-oncall-checklist-025.md
note_type: guide
status: active
tags:
- logging
- security
- oncall-checklist
aliases:
- error_log_100pct 值班处置清单
- 可观测性指标 r025
summary: 针对 alert-router 的可观测性指标场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `alert-router` 告警后先核对近 `30` 分钟错误率是否突破 `1.0%` 以及 `ci-builder` 是否有同步波动。
2. 检查运行时配置 `error_log_100pct` 与 `info_sample_rate` 是否在近期变更中偏离基线（参考编号 `r025`）。
3. 若判定受错误全量保留或敏感字段掩码影响，立即按应急开关收敛 `redact_keys` 并记录示例节点 `198.51.100.42` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `469ms` 以上超过 `30` 分钟，升级至领域值班负责人协同排查磁盘写满防御。
